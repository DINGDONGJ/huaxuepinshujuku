"""Incremental full-text index for the local regulation library."""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from threading import Lock, RLock
from unicodedata import normalize

from regulation_content_indexer import OLE_HEADER, RegulationContentIndexer


BASE_DIR = Path(__file__).resolve().parent
EXTENSIONS = {'.pdf', '.doc', '.docx'}
PDF_VERSION = 2
INDEX_VERSION = 1
WORD_LOCK = RLock()
CAS_PATTERN = re.compile(r'(?<![\d-])\d{2,7}-\d{2}-\d(?![\d-])')
HAN_PATTERN = re.compile(r'[\u3400-\u9fff]+')
HAZARD_DISTANCE = 140
CHEMICAL_PREFIXES = ('苯', '聚', '二', '三', '四', '五', '六', '溴', '氯', '氟', '碘')
CHEMICAL_SUFFIXES = ('胺', '钠', '钾', '锂', '镁', '钙', '钡', '铵', '醚', '酯', '基', '盐酸盐')
GENERIC_TERMS = {
    '危险化学品', '化学品', '安全生产', '安全管理', '职业健康', '应急',
    '危险品', '标准', '国家标准', '法律法规', '未知', '无资料', '不适用',
}


def title_key(title):
    title = normalize('NFKC', title).strip()
    suffix = Path(title).suffix.lower()
    if suffix in EXTENSIONS:
        title = title[:-len(suffix)]
    title = re.sub(r'^(?:\d+_)+|_(?:\d{8})?$', '', title)
    title = re.sub(r'(\d{4})年版', r'\1版', title)
    return re.sub(r'[\W_]+', '', title.casefold())


def clean_text(text):
    text = normalize('NFKC', text.replace('\r\n', '\n').replace('\r', '\n')).casefold()
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'(?<=[\u3400-\u9fff]) (?=[\u3400-\u9fff])', '', text)
    text = re.sub(r'(?<=\d) *- *(?=\d)', '-', text)
    return text.strip()


@lru_cache(maxsize=1)
def _chemical_names():
    names = set()
    for path in (BASE_DIR / 'msds_json').glob('*.json'):
        try:
            record = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            continue
        names.add(clean_text(record.get('chemical_info', {}).get('中文名') or ''))
        names.update(clean_text(alias) for alias in record.get('aliases') or [] if isinstance(alias, str))
    return names


@lru_cache(maxsize=128)
def _chemical_patterns(term):
    if not HAN_PATTERN.fullmatch(term):
        if term.isascii():
            return re.compile(r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])'), ()
        return re.compile(re.escape(term)), ()

    longer_names = {
        name for name in _chemical_names() if len(name) > len(term) and term in name and HAN_PATTERN.fullmatch(name)
    }
    longer_names.update(prefix + term for prefix in CHEMICAL_PREFIXES)
    longer_names.update(term + suffix for suffix in CHEMICAL_SUFFIXES)
    related = tuple(re.compile(re.escape(name)) for name in longer_names)
    return re.compile(re.escape(term)), related


def _chemical_hits(text, names):
    hits = {}
    for term in sorted(names, key=lambda name: (-len(name), name)):
        pattern, related = _chemical_patterns(term)
        if term not in text or any(term in hit for hit in hits):
            continue
        for match in pattern.finditer(text):
            left = max(0, match.start() - 36)
            right = match.end() + 36
            if any(
                longer.start() <= match.start() and longer.end() >= match.end()
                for variant in related
                for longer in variant.finditer(text, left, right)
            ):
                continue
            hits[term] = match.start()
            break
    return hits


def _nearby_hazard_hits(text, terms):
    positions = sorted((match.start(), term) for term in terms for match in re.finditer(re.escape(term), text))
    for (start, first), (end, second) in zip(positions, positions[1:]):
        if first != second and first not in second and second not in first and end - start <= HAZARD_DISTANCE:
            if text.count('\n', start, end) <= 2:
                return (first, second), text[start:end + len(second)]
    return (), ''


def _record(relative_path):
    path = Path(relative_path)
    folders = path.parts[:-1]
    category = next(
        (name for name in folders if name in {'国家标准', '行业标准', '地方标准', '团体标准', '法律法规', '名录'}),
        folders[0] if folders and folders[0] != '化学品法规pdf' else '法规名录'
    )
    title = re.sub(r'^(?:\d+_)+|_$', '', path.stem).strip('+')
    return {
        'file': relative_path,
        'name': title,
        'title': title,
        'category': category,
        'format': path.suffix.lower()[1:],
    }


class RegulationLibrary:
    def __init__(self, root=BASE_DIR / '条例', index_path=BASE_DIR / 'regulation_library.sqlite3'):
        self.root = Path(root).resolve()
        self.index_path = Path(index_path).resolve()
        self.word_lock = WORD_LOCK
        self._refresh_lock = Lock()

    def _paths(self):
        for path in self.root.rglob('*'):
            if path.suffix.lower() in EXTENSIONS and not path.name.startswith('~$'):
                if path.is_file() and not path.is_symlink():
                    yield path

    def list_files(self):
        return [_record(path.relative_to(self.root).as_posix()) for path in sorted(self._paths())]

    def resolve(self, relative_path):
        path = self.root / relative_path
        if path.suffix.lower() not in EXTENSIONS:
            return None
        try:
            path = path.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None
        return path if path.is_relative_to(self.root) and path.is_file() else None

    def _connect(self):
        connection = sqlite3.connect(self.index_path)
        connection.row_factory = sqlite3.Row
        return connection

    def _markdown(self, path):
        relative = path.relative_to(self.root)
        if path.suffix.lower() == '.pdf' and relative.parts[0] == '化学品法规pdf':
            paired = self.root.joinpath('化学品法规md', *relative.parts[1:]).with_suffix('.md')
            if paired.is_file() and paired.stat().st_mtime_ns >= path.stat().st_mtime_ns:
                return paired
        return None

    @staticmethod
    def _read_pdf(path, executable):
        if executable:
            result = subprocess.run(
                [executable, '-enc', 'UTF-8', '-layout', str(path), '-'],
                capture_output=True,
                timeout=120,
            )
            if result.returncode == 0:
                pages = result.stdout.decode('utf-8', errors='replace').split('\f')
                if pages and not pages[-1]:
                    pages.pop()
                return RegulationLibrary._fill_missing_pdf_pages(path, pages)

        from pypdf import PdfReader

        pages = [page.extract_text() or '' for page in PdfReader(path).pages]
        return RegulationLibrary._fill_missing_pdf_pages(path, pages)

    @staticmethod
    def _fill_missing_pdf_pages(path, pages):
        missing = [index for index, text in enumerate(pages, 1) if not text.strip()]
        renderer = shutil.which('pdftoppm')
        script = BASE_DIR / 'ocr_regulation_pdf.ps1'
        if missing and os.name == 'nt' and renderer and script.is_file():
            try:
                result = subprocess.run(
                    [
                        'powershell.exe', '-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass',
                        '-File', str(script), '-PdfPath', str(path),
                        '-Pages', ','.join(map(str, missing)), '-RendererPath', renderer,
                    ],
                    capture_output=True,
                    encoding='utf-8-sig',
                    timeout=max(120, 10 * len(missing)),
                    check=True,
                )
                for row in json.loads(result.stdout):
                    if row['text'].strip():
                        pages[row['page'] - 1] = row['text']
            except (subprocess.SubprocessError, OSError, ValueError) as problem:
                print(f'OCR 失败，保留可读取的 PDF 正文: {path.name} ({problem})', flush=True)
        return '\n'.join(pages)

    def refresh(self, retry_errors=False):
        """Reconcile additions, edits and deletions with the persistent index."""
        with self._refresh_lock:
            return self._refresh(retry_errors)

    def _refresh(self, retry_errors):
        if not self.root.is_dir():
            raise FileNotFoundError(f'法规目录不存在: {self.root}')
        self.index_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(self._connect()) as connection, connection:
            connection.execute('PRAGMA journal_mode = WAL')
            connection.execute("""
                CREATE TABLE IF NOT EXISTS documents (
                    file TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    text TEXT NOT NULL,
                    error TEXT
                )
            """)
            if connection.execute('PRAGMA user_version').fetchone()[0] < INDEX_VERSION:
                connection.execute('BEGIN IMMEDIATE')
                connection.execute('DROP TABLE IF EXISTS content_index')
                connection.execute("""
                    CREATE VIRTUAL TABLE content_index USING fts5(
                        text, content='documents', tokenize='trigram'
                    )
                """)
                connection.execute("INSERT INTO content_index(content_index) VALUES ('rebuild')")
                connection.execute(f'PRAGMA user_version = {INDEX_VERSION}')
                connection.commit()
            previous = {
                row['file']: row
                for row in connection.execute('SELECT rowid, file, fingerprint, error FROM documents')
            }
            found = set()
            pending = {}
            errors = []
            added = updated = 0
            for path in sorted(self._paths()):
                relative = path.relative_to(self.root).as_posix()
                found.add(relative)
                try:
                    metadata = path.stat()
                    markdown = self._markdown(path)
                    version = PDF_VERSION if path.suffix.lower() == '.pdf' and not markdown else 1
                    fingerprint = f'{version}:{metadata.st_size}:{metadata.st_mtime_ns}'
                    if markdown:
                        paired = markdown.stat()
                        fingerprint += f':{paired.st_size}:{paired.st_mtime_ns}'
                except OSError as problem:
                    errors.append({'file': relative, 'error': str(problem)})
                    continue

                old = previous.get(relative)
                if old is None or fingerprint != old['fingerprint'] or retry_errors and old['error']:
                    pending[relative] = (path, markdown, fingerprint)
                    added += old is None
                    updated += old is not None

            legacy = set()
            for relative, (path, _, _) in pending.items():
                if path.suffix.lower() == '.doc':
                    legacy.add(relative)
                elif path.suffix.lower() == '.docx':
                    try:
                        with path.open('rb') as source:
                            if source.read(len(OLE_HEADER)) == OLE_HEADER:
                                legacy.add(relative)
                    except OSError:
                        # The normal extraction loop records unreadable files individually.
                        pass

            extractor = RegulationContentIndexer(word_folder=str(self.root))
            legacy_texts = {}
            legacy_error = None
            if legacy:
                try:
                    with self.word_lock:
                        legacy_texts = extractor._extract_legacy_doc_texts(legacy)
                except (OSError, RuntimeError, subprocess.SubprocessError) as problem:
                    legacy_error = str(problem)
            pdftotext = shutil.which('pdftotext')

            deleted = previous.keys() - found
            for relative in deleted:
                self._remove_from_index(connection, previous[relative]['rowid'])
                connection.execute('DELETE FROM documents WHERE file = ?', (relative,))

            for number, (relative, (path, markdown, fingerprint)) in enumerate(pending.items(), 1):
                content = ''
                error = None
                try:
                    if relative in legacy:
                        imported = legacy_texts.get(relative, {})
                        if legacy_error or imported.get('error') or not imported:
                            raise ValueError(legacy_error or imported.get('error') or 'WPS未返回文档内容')
                        content = imported['content']
                    elif path.suffix.lower() == '.docx':
                        content = extractor._read_docx(path)
                    elif markdown:
                        content = markdown.read_text(encoding='utf-8-sig')
                    else:
                        content = self._read_pdf(path, pdftotext)
                except Exception as problem:
                    error = str(problem)
                content = clean_text(content)
                old = previous.get(relative)
                if old:
                    self._remove_from_index(connection, old['rowid'])
                rowid = connection.execute("""
                    INSERT INTO documents (file, title, fingerprint, text, error) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(file) DO UPDATE SET title=excluded.title, fingerprint=excluded.fingerprint,
                        text=excluded.text, error=excluded.error
                    RETURNING rowid
                """, (relative, _record(relative)['title'], fingerprint, content, error)).fetchone()[0]
                if content:
                    connection.execute('INSERT INTO content_index(rowid, text) VALUES (?, ?)', (rowid, content))
                if number % 500 == 0:
                    print(f'法规索引 {number}/{len(pending)}', flush=True)

            total, indexed, no_text = connection.execute("""
                SELECT count(*), coalesce(sum(text != ''), 0),
                    coalesce(sum(text = '' AND error IS NULL), 0) FROM documents
            """).fetchone()
            errors.extend(dict(row) for row in connection.execute(
                'SELECT file, error FROM documents WHERE error IS NOT NULL ORDER BY file'
            ))
            return {
                'added': added, 'updated': updated, 'deleted': len(deleted), 'total': total,
                'indexed': indexed, 'no_text': no_text, 'errors': errors,
            }

    @staticmethod
    def _remove_from_index(connection, rowid):
        connection.execute("""
            INSERT INTO content_index(content_index, rowid, text)
            SELECT 'delete', rowid, text FROM documents WHERE rowid = ? AND text != ''
        """, (rowid,))

    def search(
        self, cas_number=None, names=(), cited_titles=(), hazards=(), reference_titles=None, max_results=None
    ):
        reference_keys = {title_key(title): reason for title, reason in (reference_titles or {}).items() if title}
        citation_keys = {title_key(title): title for title in cited_titles if title}
        names = {clean_text(name) for name in names if name and len(name.strip()) >= 2}
        hazards = {clean_text(hazard) for hazard in hazards if hazard and len(hazard.strip()) >= 3}
        names.difference_update(GENERIC_TERMS)
        hazards.difference_update(GENERIC_TERMS)
        cas_number = clean_text(cas_number) if cas_number and CAS_PATTERN.fullmatch(clean_text(cas_number)) else ''
        matches = {}

        for item in self.list_files():
            key = title_key(item['title'])
            title = clean_text(item['title'])
            found = []
            if key and key in citation_keys:
                found.append((100, f'MSDS第15章引用《{citation_keys[key]}》', item['title']))
            if key and key in reference_keys:
                found.append((90, reference_keys[key], item['title']))
            if cas_number and cas_number in CAS_PATTERN.findall(title):
                found.append((80, f'法规标题含CAS号 {cas_number}', item['title']))
            title_names = _chemical_hits(title, names)
            if title_names:
                found.append((70, f'法规标题提及化学品名称：{", ".join(title_names)}', item['title']))
            title_hazards = _term_matches(title, hazards)
            if title_hazards:
                found.append((60, f'法规标题涉及MSDS危险类别：{", ".join(title_hazards)}', item['title']))
            matches[item['file']] = (item, found)

        if self.index_path.is_file() and (cas_number or names or hazards):
            for row in self._search_text(names | hazards | ({cas_number} if cas_number else set())):
                if row['file'] not in matches:
                    continue
                _, found = matches[row['file']]
                body = row['text']
                if cas_number and cas_number in CAS_PATTERN.findall(body):
                    found.append((80, f'法规正文提及CAS号 {cas_number}', _excerpt(body, cas_number)))
                body_names = _chemical_hits(body, names)
                if body_names:
                    first_name = next(iter(body_names))
                    found.append((50, f'法规正文提及化学品名称：{", ".join(body_names)}',
                                  _excerpt(body, first_name, body_names[first_name])))
                body_hazards, hazard_excerpt = _nearby_hazard_hits(body, hazards)
                if body_hazards:
                    found.append((40, f'法规正文涉及MSDS危险类别：{", ".join(body_hazards)}',
                                  ' '.join(hazard_excerpt.split())))

        results = []
        for item, found in matches.values():
            if found:
                score, reason, evidence = max(found, key=lambda match: match[0])
                results.append({
                    **item,
                    'reason': reason,
                    'priority': 1 if score >= 90 else 2 if score >= 60 else 3,
                    'score': score,
                    'evidence': evidence,
                })
        results.sort(key=lambda item: (-item['score'], item['file']))
        return results[:max_results]

    def _search_text(self, terms):
        long_terms = [f'"{term.replace(chr(34), chr(34) * 2)}"' for term in sorted(terms) if len(term) >= 3]
        short_terms = sorted(term for term in terms if len(term) < 3)
        with closing(self._connect()) as connection:
            indexed = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_index'"
            ).fetchone()
            if not indexed:
                return
            if short_terms:
                checks = ' OR '.join('instr(text, ?) > 0' for _ in short_terms)
                if long_terms:
                    checks += ' OR rowid IN (SELECT rowid FROM content_index WHERE content_index MATCH ?)'
                parameters = short_terms + ([' OR '.join(long_terms)] if long_terms else [])
                yield from connection.execute(f'SELECT file, text FROM documents WHERE {checks}', parameters)
            else:
                yield from connection.execute("""
                    SELECT doc.file, doc.text FROM content_index
                    JOIN documents AS doc ON doc.rowid = content_index.rowid
                    WHERE content_index MATCH ?
                """, (' OR '.join(long_terms),))


def _term_matches(text, terms):
    hits = []
    for term in sorted(terms, key=lambda word: (-len(word), word)):
        if term in text and not any(term in hit for hit in hits):
            if not term.isascii() or re.search(r'(?<![a-z0-9])' + re.escape(term) + r'(?![a-z0-9])', text):
                hits.append(term)
    return hits


def _excerpt(text, term, index=None):
    if index is None:
        index = text.find(term)
    start = max(0, index - 45)
    end = index + len(term) + 45
    return ' '.join(text[start:end].split())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='建立或更新条例目录的法规索引')
    parser.add_argument('--retry-errors', action='store_true', help='重新提取上次读取失败的文件')
    args = parser.parse_args()
    print(json.dumps(RegulationLibrary().refresh(retry_errors=args.retry_errors), indent=2))

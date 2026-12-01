"""
法规内容索引构建器
用于构建法规文本的关键词索引，提高内容匹配性能
"""

import os
import json
import re
import subprocess
import tempfile
import zipfile
from collections import defaultdict
from pathlib import Path
from xml.etree import ElementTree
from unicodedata import normalize


OLE_HEADER = bytes.fromhex('d0cf11e0a1b11ae1')
WORD_NAMESPACE = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'

class RegulationContentIndexer:
    """法规内容索引器"""
    
    def __init__(
        self,
        md_folder='化学品法规md',
        index_file='regulation_content_index.json',
        word_folder='安全生产条例',
        word_index_file='regulation_word_content_index.json'
    ):
        self.md_folder = os.path.join(os.path.dirname(__file__), md_folder)
        self.index_file = os.path.join(os.path.dirname(__file__), index_file)
        self.word_folder = Path(os.path.join(os.path.dirname(__file__), word_folder))
        self.word_index_file = Path(os.path.join(os.path.dirname(__file__), word_index_file))
        self.index = {
            'metadata': {},  # 文件元数据
            'keyword_index': {},  # 关键词倒排索引
            'stats': {}  # 统计信息
        }
        self.word_index = {'metadata': {}, 'keyword_index': {}}
        self.word_titles = defaultdict(list)
    
    def build_index(self):
        """构建完整索引"""
        print("🔨 开始构建法规内容索引...")
        
        # 遍历所有MD文件
        md_files = list(Path(self.md_folder).rglob('*.md'))
        total = len(md_files)
        print(f"📁 找到 {total} 个法规文件")
        
        for idx, md_path in enumerate(md_files, 1):
            if idx % 50 == 0:
                print(f"   处理进度: {idx}/{total} ({idx*100//total}%)")
            
            self._index_file(md_path)
        
        # 保存索引
        self._save_index()
        print(f"✅ 索引构建完成！共索引 {len(self.index['metadata'])} 个文件")
        print(f"📊 关键词总数: {len(self.index['keyword_index'])}")

    def build_word_index(self):
        """为DOC和DOCX法规建立独立倒排索引"""
        word_files = sorted(
            path for path in self.word_folder.rglob('*')
            if path.is_file() and path.suffix.lower() in ('.doc', '.docx') and not path.name.startswith('~$')
        )
        legacy_paths = set()
        for path in word_files:
            with path.open('rb') as source:
                if path.suffix.lower() == '.doc' or source.read(len(OLE_HEADER)) == OLE_HEADER:
                    legacy_paths.add(path.relative_to(self.word_folder).as_posix())
        legacy_texts = self._extract_legacy_doc_texts(legacy_paths) if legacy_paths else {}
        index = {'metadata': {}, 'keyword_index': {}, 'stats': {}}
        errors = []

        for number, path in enumerate(word_files, 1):
            relative_path = path.relative_to(self.word_folder).as_posix()
            index_path = f'word/{relative_path}'
            try:
                if relative_path not in legacy_paths:
                    content = self._read_docx(path)
                else:
                    entry = legacy_texts.get(relative_path)
                    if entry is None:
                        raise ValueError('WPS没有返回该文档的文本')
                    if entry.get('error'):
                        raise ValueError(entry['error'])
                    content = entry.get('content', '')
                if not content.strip():
                    raise ValueError('文档没有可索引的正文')

                title = path.stem
                index['metadata'][index_path] = {
                    'title': title,
                    'relative_path': relative_path,
                    'format': path.suffix.lower()[1:],
                    'size': len(content),
                    'category': '安全生产条例'
                }
                for keyword in set(re.findall(r'(?<![\d-])\d{2,7}-\d{2}-\d(?![\d-])', content)):
                    index['keyword_index'].setdefault(keyword, []).append(index_path)
            except Exception as error:
                errors.append({'file': relative_path, 'error': str(error)})

            if number % 100 == 0:
                print(f'   Word法规索引进度: {number}/{len(word_files)}')

        index['stats'] = {
            'total_files': len(index['metadata']),
            'total_keywords': len(index['keyword_index']),
            'categories': self._count_categories_for_index(index)
        }
        self._write_json_atomic(self.word_index_file, index)
        error_file = self.word_index_file.with_name('regulation_word_import_errors.json')
        self._write_json_atomic(error_file, errors)
        return {
            'source_files': len(word_files),
            'indexed_docx': sum(item['format'] == 'docx' for item in index['metadata'].values()),
            'indexed_doc': sum(item['format'] == 'doc' for item in index['metadata'].values()),
            'failed_files': len(errors),
            'keywords': len(index['keyword_index'])
        }

    def _read_docx(self, path):
        from docx import Document

        try:
            document = Document(path)
        except KeyError:
            # Some packages reference a missing custom UI part but retain the complete body.
            with zipfile.ZipFile(path) as archive:
                body = ElementTree.fromstring(archive.read('word/document.xml')).find(f'{WORD_NAMESPACE}body')
            if body is None:
                raise ValueError('DOCX文档缺少正文')
            parts = []
            for block in body:
                if block.tag == f'{WORD_NAMESPACE}p':
                    text = ''.join(node.text or '' for node in block.iter(f'{WORD_NAMESPACE}t'))
                    if text.strip():
                        parts.append(text)
                elif block.tag == f'{WORD_NAMESPACE}tbl':
                    for row in block.findall(f'{WORD_NAMESPACE}tr'):
                        cells = []
                        for cell in row.findall(f'{WORD_NAMESPACE}tc'):
                            cell_paragraphs = (
                                ''.join(node.text or '' for node in paragraph.iter(f'{WORD_NAMESPACE}t'))
                                for paragraph in cell.iter(f'{WORD_NAMESPACE}p')
                            )
                            cell_text = ' '.join(text for text in cell_paragraphs if text.strip())
                            if cell_text:
                                cells.append(cell_text)
                        if cells:
                            parts.append(' '.join(cells))
            return '\n'.join(parts)

        parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
        for table in document.tables:
            for row in table.rows:
                row_text = ' '.join(cell.text.strip() for cell in row.cells if cell.text.strip())
                if row_text:
                    parts.append(row_text)
        return '\n'.join(parts)

    def _extract_legacy_doc_texts(self, relative_paths):
        if os.name != 'nt':
            raise RuntimeError('读取DOC文件需要Windows和已注册的KWPS.Application')

        script = Path(__file__).with_name('extract_legacy_doc_text.ps1')
        if not script.is_file():
            raise FileNotFoundError(f'缺少旧版Word提取脚本: {script.name}')

        with tempfile.TemporaryDirectory() as temporary_directory:
            input_path = Path(temporary_directory) / 'legacy_doc_paths.json'
            input_path.write_text(json.dumps(sorted(relative_paths), ensure_ascii=False), encoding='utf-8')
            output_path = Path(temporary_directory) / 'legacy_doc_text.jsonl'
            result = subprocess.run(
                [
                    'powershell.exe', '-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass',
                    '-File', str(script),
                    '-SourceDirectory', str(self.word_folder),
                    '-InputPath', str(input_path),
                    '-OutputPath', str(output_path)
                ],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=1800
            )
            if result.returncode != 0:
                raise RuntimeError(f'WPS提取DOC正文失败: {result.stderr[-1000:]}')

            records = {}
            with open(output_path, 'r', encoding='utf-8-sig') as source:
                for line in source:
                    if line.strip():
                        record = json.loads(line)
                        records[record['relative_path']] = record
            return records

    @staticmethod
    def _write_json_atomic(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                'w', encoding='utf-8', dir=path.parent, delete=False
            ) as output:
                temporary_path = Path(output.name)
                json.dump(value, output, ensure_ascii=False)
            os.replace(temporary_path, path)
        finally:
            if temporary_path and temporary_path.exists():
                temporary_path.unlink()
    
    def _index_file(self, md_path):
        """索引单个文件"""
        try:
            # 读取文件内容
            with open(md_path, 'r', encoding='utf-8') as f:
                content = f.read()
            
            # 获取相对路径（用于映射到PDF）
            rel_path = os.path.relpath(md_path, self.md_folder)
            # 统一使用正斜杠（兼容web URL）
            rel_path = rel_path.replace('\\', '/')
            pdf_path = rel_path.replace('.md', '.pdf')
            
            # 使用文件名作为标题（最准确）
            title = os.path.basename(md_path).replace('.md', '')
            
            # 存储元数据
            self.index['metadata'][pdf_path] = {
                'title': title,
                'md_path': str(md_path),
                'size': len(content),
                'category': self._get_category(rel_path)
            }
            
            # 提取关键词并建立倒排索引（标题+内容）
            keywords = self._extract_keywords(content, title)
            for keyword in keywords:
                if keyword not in self.index['keyword_index']:
                    self.index['keyword_index'][keyword] = []
                self.index['keyword_index'][keyword].append(pdf_path)
        
        except Exception as e:
            print(f"⚠️  处理文件失败: {md_path}, 错误: {e}")
    
    def _extract_keywords(self, content, title=''):
        """从标题和内容中提取关键词"""
        keywords = set()
        
        # 0. 从标题中提取关键词（高权重）
        if title:
            # 标题分词：按空格、斜杠、冒号分割
            title_words = re.split(r'[/：:\s]+', title)
            for word in title_words:
                word = word.strip()
                if len(word) >= 2:  # 至少2个字符
                    keywords.add(word)
            
            # 特别提取标题中的部分编号（如"第18部分"）
            part_numbers = re.findall(r'第(\d+)部分', title)
            for num in part_numbers:
                keywords.add(f'第{num}部分')
            
            # 提取标题中的标准编号
            standard_codes = re.findall(r'(GB|HG/T|SN/T)\s*\d+', title)
            keywords.update(standard_codes)
        
        # 1. 提取危险性关键词
        hazard_patterns = [
            r'(易燃|易爆|有毒|腐蚀|氧化|爆炸|燃烧|刺激|致癌|致突变)',
            r'(急性毒性|慢性毒性|皮肤腐蚀|眼损伤|呼吸致敏|皮肤致敏)',
            r'(生殖毒性|靶器官毒性|吸入危害|水生环境)',
            r'(类别\s*[1-4A-E])',
        ]
        
        for pattern in hazard_patterns:
            matches = re.findall(pattern, content, re.IGNORECASE)
            keywords.update(matches)
        
        # 2. 提取GHS分类关键词
        ghs_keywords = [
            '易燃液体', '易燃气体', '易燃固体', '爆炸物', '氧化性液体', 
            '氧化性固体', '氧化性气体', '加压气体', '自反应物质', 
            '自燃液体', '自燃固体', '自热物质', '遇水放出易燃气体',
            '有机过氧化物', '金属腐蚀物', '急性毒性', '皮肤腐蚀',
            '严重眼损伤', '呼吸道致敏', '皮肤致敏', '生殖细胞致突变',
            '致癌性', '生殖毒性', '特异性靶器官毒性', '吸入危害',
            '对水生环境的危害', '对臭氧层的危害'
        ]
        
        for keyword in ghs_keywords:
            if keyword in content:
                keywords.add(keyword)
        
        # 3. 提取运输分类关键词
        transport_patterns = [
            r'UN\s*(\d{4})',
            r'联合国编号\s*(\d{4})',
            r'运输危险类别\s*[：:]\s*(\d)',
            r'(海洋污染物)'
        ]
        
        for pattern in transport_patterns:
            matches = re.findall(pattern, content)
            keywords.update(str(m) for m in matches if m)
        
        # 4. 提取理化特性关键词
        property_keywords = ['闪点', '沸点', '熔点', '爆炸极限', '自燃温度', 
                            '蒸气压', '密度', '溶解性', '粘度']
        keywords.update(kw for kw in property_keywords if kw in content)
        
        # 5. 提取法规名称关键词
        regulation_patterns = [
            r'《(.+?)》',
            r'GB\s*\d+[.\-\d]*',
            r'HG/T\s*\d+',
            r'SN/T\s*\d+'
        ]
        
        for pattern in regulation_patterns:
            matches = re.findall(pattern, content)
            keywords.update(matches)
        
        return keywords
    
    def _get_category(self, rel_path):
        """获取法规分类"""
        if '国家标准' in rel_path:
            return '国家标准'
        elif '行业标准' in rel_path:
            return '行业标准'
        elif '法律法规' in rel_path:
            return '法律法规'
        elif '团体标准' in rel_path:
            return '团体标准'
        else:
            return '其他'
    
    def _save_index(self):
        """保存索引到文件"""
        # 计算统计信息
        self.index['stats'] = {
            'total_files': len(self.index['metadata']),
            'total_keywords': len(self.index['keyword_index']),
            'categories': self._count_categories()
        }
        
        with open(self.index_file, 'w', encoding='utf-8') as f:
            json.dump(self.index, f, ensure_ascii=False, indent=2)
        
        print(f"💾 索引已保存到: {self.index_file}")
    
    def _count_categories(self):
        """统计各分类文件数"""
        return self._count_categories_for_index(self.index)

    @staticmethod
    def _count_categories_for_index(index):
        categories = defaultdict(int)
        for meta in index['metadata'].values():
            categories[meta['category']] += 1
        return dict(categories)
    
    def load_index(self):
        """加载索引"""
        pdf_index_file = Path(self.index_file)
        if pdf_index_file.is_file():
            with pdf_index_file.open(encoding='utf-8') as source:
                self.index = json.load(source)

        if self.word_index_file.is_file():
            with self.word_index_file.open(encoding='utf-8') as source:
                self.word_index = json.load(source)
            self.word_titles.clear()
            for file_path, meta in self.word_index['metadata'].items():
                self.word_titles[self._word_title_key(meta['title'])].append(file_path)

        return pdf_index_file.is_file() or self.word_index_file.is_file()

    @staticmethod
    def _word_title_key(title):
        title = normalize('NFKC', title).strip().strip('《》')
        return re.sub(r'\s+|_(?:\d{8})?$', '', title).casefold()

    def search_word_regulations(self, cas_number, cited_titles, reference_titles, max_results=5):
        """按 CAS、法规标题和名录提供 Word 法规参考。"""
        matches = {}
        metadata = self.word_index['metadata']

        def add_match(file_path, score, reason):
            meta = metadata[file_path]
            key = self._word_title_key(meta['title'])
            dated_suffix = re.search(r'_(\d{8})$', meta['title'])
            file_date = dated_suffix[1] if dated_suffix else ''
            rank = (score, file_date, file_path)
            if key not in matches or rank > matches[key][0]:
                matches[key] = (rank, {
                    'file': file_path,
                    'title': meta['title'],
                    'score': score,
                    'category': meta['category'],
                    'format': meta['format'],
                    'reason': reason
                })

        for title, catalog in reference_titles.items():
            for file_path in self.word_titles.get(self._word_title_key(title), ()):
                add_match(file_path, 1, f'MSDS显示列入《{catalog}》，法规主题参考')
        for title in cited_titles:
            for file_path in self.word_titles.get(self._word_title_key(title), ()):
                add_match(file_path, 3, f'MSDS第15章提及《{title}》')
        for file_path in self.word_index['keyword_index'].get(cas_number, ()):
            add_match(file_path, 5, f'法规正文提及CAS号 {cas_number}')

        ranked = sorted(matches.values(), key=lambda match: match[0], reverse=True)
        return [match for _, match in ranked[:max_results]]
    
    def search_by_keywords(self, keywords, max_results=20):
        """根据关键词搜索法规"""
        # 统计每个法规的关键词命中数
        file_scores = defaultdict(int)
        
        for keyword in keywords:
            # 精确匹配
            if keyword in self.index['keyword_index']:
                for pdf_path in self.index['keyword_index'][keyword]:
                    file_scores[pdf_path] += 1
            
            # 模糊匹配（包含关系）
            for idx_keyword in self.index['keyword_index']:
                if keyword in idx_keyword or idx_keyword in keyword:
                    for pdf_path in self.index['keyword_index'][idx_keyword]:
                        file_scores[pdf_path] += 0.5
        
        # 按分数排序
        sorted_files = sorted(file_scores.items(), key=lambda x: x[1], reverse=True)
        
        # 返回结果
        results = []
        for pdf_path, score in sorted_files[:max_results]:
            if score >= 1:  # 至少命中一个关键词
                meta = self.index['metadata'].get(pdf_path, {})
                results.append({
                    'file': pdf_path,
                    'title': meta.get('title', ''),
                    'score': score,
                    'category': meta.get('category', ''),
                    'format': meta.get('format', 'pdf'),
                    'reason': f'内容匹配度：{int(score)}个关键词'
                })
        
        return results


def main():
    """主函数：构建索引"""
    indexer = RegulationContentIndexer()
    indexer.build_index()


if __name__ == '__main__':
    main()


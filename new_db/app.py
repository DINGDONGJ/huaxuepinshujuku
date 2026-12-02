"""
精简版危化品数据库 - Web应用
专业化查询界面
"""

from flask import Flask, abort, render_template, request, jsonify, send_from_directory, send_file, url_for
import pymysql
import json
import hmac
import subprocess
import tempfile
from io import BytesIO
from decimal import Decimal
from datetime import datetime
import os
from unicodedata import normalize
import re
from functools import lru_cache
from pathlib import Path
from threading import Event, Lock, Thread
from regulation_library import RegulationLibrary
from ai_analyzer import analyze_compatibility_with_ai, extract_chapter_summary
from smart_chapter_locator import SmartChapterLocator

# 初始化智能章节定位器
chapter_locator = SmartChapterLocator()

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 限制上传文件大小为16MB
app.config['UPLOAD_FOLDER'] = 'uploads'

# 确保文件夹存在
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

REGULATION_ROOT = Path(app.root_path) / '条例'
regulation_library = RegulationLibrary(root=REGULATION_ROOT)
regulation_refresh_lock = Lock()
regulation_refresh_thread = None


def start_regulation_refresh():
    """首次启动后在后台检查法规文件变更。"""
    global regulation_refresh_thread

    with regulation_refresh_lock:
        if regulation_refresh_thread is not None:
            return

        def refresh_loop():
            interval = Event()
            while True:
                try:
                    summary = regulation_library.refresh()
                    if any(summary.get(key) for key in ('added', 'updated', 'deleted')):
                        app.logger.info('法规索引更新 %s', {
                            key: summary.get(key) for key in ('total', 'indexed', 'no_text', 'added', 'updated', 'deleted')
                        })
                        if summary.get('errors'):
                            app.logger.warning('有 %d 份法规文件读取失败', len(summary['errors']))
                except Exception:
                    app.logger.exception('法规索引更新失败')
                interval.wait(10)

        regulation_refresh_thread = Thread(target=refresh_loop, name='regulation-index', daemon=True)
        regulation_refresh_thread.start()

# 初始化语义搜索引擎（可选功能，静默加载）
semantic_engine = None
try:
    from semantic_search_engine import LocalSemanticSearchEngine
    SEMANTIC_SEARCH_AVAILABLE = True
except:
    LocalSemanticSearchEngine = None
    SEMANTIC_SEARCH_AVAILABLE = False

# 数据库配置
DB_CONFIG = {
    'host': 'localhost',
    'user': 'root',
    'password': '1234',  # 请填入您的MySQL密码
    'database': '危化品简化数据库',
    'charset': 'utf8mb4',
    'cursorclass': pymysql.cursors.DictCursor
}

def get_db_connection():
    """获取数据库连接"""
    return pymysql.connect(**DB_CONFIG)


def debug_search_log(message):
    """记录search接口调试日志"""
    try:
        log_path = os.path.join(os.path.dirname(__file__), 'search_debug.log')
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(f"{datetime.now().isoformat()} {message}\n")
    except Exception:
        pass


def get_json_object():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def require_admin():
    expected_key = os.environ.get('ADMIN_API_KEY', '')
    if not expected_key:
        return jsonify({'error': '管理员写接口未启用，请配置ADMIN_API_KEY'}), 503
    provided_key = request.headers.get('X-Admin-Key', '')
    if not hmac.compare_digest(provided_key, expected_key):
        return jsonify({'error': '管理员密钥无效'}), 401
    return None


def find_chemical_matches(cursor, keyword):
    escaped_keyword = keyword.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    exact_token = f"%|{escaped_keyword.replace(' ', '').lower()}|%"

    cursor.execute("""
        SELECT DISTINCT c.编号, c.CAS号, c.中文名, c.英文名,
            CASE
                WHEN c.CAS号 = %s THEN 0
                WHEN c.中文名 = %s THEN 1
                WHEN c.英文名 = %s THEN 2
                ELSE 3
            END AS 匹配级别
        FROM 化学品 c
        WHERE c.CAS号 = %s
           OR c.中文名 = %s
           OR c.英文名 = %s
           OR LOWER(CONCAT('|', REPLACE(COALESCE(c.英文名, ''), ' ', ''), '|')) LIKE %s ESCAPE '\\\\'
           OR EXISTS (
               SELECT 1 FROM 化学品别名 a
               WHERE a.化学品编号 = c.编号 AND a.别名 = %s
           )
        ORDER BY 匹配级别, c.编号
        LIMIT 11
    """, (
        keyword, keyword, keyword,
        keyword, keyword, keyword, exact_token, keyword
    ))
    exact_matches = cursor.fetchall()
    if exact_matches:
        best_rank = exact_matches[0]['匹配级别']
        return [
            {key: row[key] for key in ('编号', 'CAS号', '中文名', '英文名')}
            for row in exact_matches if row['匹配级别'] == best_rank
        ], 'exact'

    contains = f'%{escaped_keyword}%'
    prefix = f'{escaped_keyword}%'
    english_token_prefix = f"%|{escaped_keyword.lower()}%|"
    cursor.execute("""
        SELECT c.编号, c.CAS号, c.中文名, c.英文名,
            CASE
                WHEN c.中文名 LIKE %s ESCAPE '\\\\' THEN 0
                WHEN EXISTS (
                    SELECT 1 FROM 化学品别名 a
                    WHERE a.化学品编号 = c.编号 AND a.别名 LIKE %s ESCAPE '\\\\'
                ) THEN 1
                WHEN LOWER(CONCAT('|', COALESCE(c.英文名, ''), '|')) LIKE %s ESCAPE '\\\\' THEN 2
                WHEN c.中文名 LIKE %s ESCAPE '\\\\' THEN 3
                WHEN EXISTS (
                    SELECT 1 FROM 化学品别名 a
                    WHERE a.化学品编号 = c.编号 AND a.别名 LIKE %s ESCAPE '\\\\'
                ) THEN 4
                ELSE 5
            END AS 匹配级别
        FROM 化学品 c
        WHERE c.中文名 LIKE %s ESCAPE '\\\\'
           OR LOWER(c.英文名) LIKE %s ESCAPE '\\\\'
           OR c.CAS号 = %s
           OR EXISTS (
               SELECT 1 FROM 化学品别名 a
               WHERE a.化学品编号 = c.编号 AND a.别名 LIKE %s ESCAPE '\\\\'
           )
        ORDER BY 匹配级别, c.中文名
        LIMIT 11
    """, (
        prefix, prefix, english_token_prefix, contains, contains,
        contains, contains, keyword, contains
    ))
    fuzzy_matches = cursor.fetchall()
    return [
        {key: row[key] for key in ('编号', 'CAS号', '中文名', '英文名')}
        for row in fuzzy_matches
    ], 'fuzzy'


def regulation_listing_status(content, regulation_name, regulation_names):
    lines = [line.strip() for line in content.splitlines()]
    for index, line in enumerate(lines):
        if regulation_name not in line:
            continue
        inline_status = line.split(regulation_name, 1)[1].lstrip('》：: ')
        for status_line in [inline_status, *lines[index + 1:index + 6]]:
            status_line = status_line.strip()
            if not status_line:
                continue
            if any(other in status_line for other in regulation_names if other != regulation_name):
                break
            normalized_status = normalize('NFKC', status_line)
            normalized_status = re.sub(r'^[^\w]+', '', normalized_status).strip()
            if re.match(r'^(?:未(?:被)?(?:列入|纳入)|不(?:予)?(?:列入|纳入)|不在|不属于)', normalized_status):
                return False
            if normalized_status == '否':
                return False
            if re.match(r'^(?:已)?(?:列入|纳入)(?:$|[（(：:,，、\s\d])', normalized_status) or normalized_status == '是':
                return True
        return None
    return None


@lru_cache(maxsize=1)
def load_regulation_rules():
    with open(Path(app.root_path) / 'regulation_mapping.json', encoding='utf-8') as source:
        return json.load(source)


def regulation_match_context(chapters):
    """整理 MSDS 中可用于匹配法规的证据。"""
    rules = load_regulation_rules()
    content = chapters.get(15, '')
    titles = list(dict.fromkeys(re.findall(r'《([^《》\r\n]+)》', content)))
    catalogs = {title.strip('《》'): rule for title, rule in rules['regulation_catalog_mapping'].items()}
    catalog_names = set(titles) | catalogs.keys()
    reference_titles = {}

    def add_files(rule, reason):
        for file_path in rule['files']:
            reference_titles.setdefault(Path(file_path).stem, reason)

    cited_titles = []
    for title in dict.fromkeys([*titles, *catalogs]):
        status = regulation_listing_status(content, title, catalog_names)
        if status is False:
            continue
        # 名录标题需要有明确列入状态，一般法规引文可直接作为匹配依据。
        is_catalog = title in catalogs or '名录' in title or '目录' in title
        if title in titles and (status is True or not is_catalog):
            cited_titles.append(title)
        if status is not True:
            continue

        reason = f'MSDS 第15章显示列入《{title}》'
        if title in catalogs:
            add_files(catalogs[title], reason)
        catalog = re.split(r'[（(]', title, maxsplit=1)[0]
        if catalog == '危险化学品目录':
            reference_titles.setdefault('中华人民共和国危险化学品安全法', reason + '，法规主题参考')
            reference_titles.setdefault('危险化学品安全管理条例', reason + '，法规主题参考')
        elif catalog == '高毒物品目录':
            reference_titles.setdefault('使用有毒物品作业场所劳动保护条例', reason + '，法规主题参考')

    chapter2 = chapters.get(2, '')
    ghs_lines = extract_block_after_heading(
        chapter2, 'GHS危险性类别', stop_prefixes=('GHS标签要素', '危险性说明')
    )
    hazards = []
    for hazard, rule in rules['ghs_category_mapping'].items():
        if any(
            line.startswith(keyword)
            for line in ghs_lines
            for keyword in rule.get('keywords', [hazard])
        ):
            hazards.append(hazard)
            add_files(rule, f'MSDS 第2章危险类别：{hazard}')

    transport_class, marine_pollutant = extract_transport_class(chapters.get(14, ''))
    transport_rule = rules['transport_class_mapping'].get(transport_class)
    if transport_rule:
        add_files(transport_rule, f'MSDS 第14章运输分类：{transport_rule["name"]}')
    if marine_pollutant:
        add_files(rules['marine_pollutant_mapping']['是'], 'MSDS 第14章标记为海洋污染物')

    for value, ranges, label, unit in (
        (extract_flash_point(chapters.get(9, '')), rules['flash_point_mapping'].values(), '闪点', '℃'),
        (extract_ld50(chapters.get(11, '')), rules['toxicity_mapping']['ld50_ranges'], 'LD50', 'mg/kg'),
        (extract_aquatic_lc50(chapters.get(12, '')), rules['aquatic_toxicity_mapping']['lc50_ranges'], 'LC50', 'mg/L'),
    ):
        if value is None:
            continue
        for rule in ranges:
            if rule.get('min', float('-inf')) <= value < rule.get('max', float('inf')):
                add_files(rule, f'MSDS {label}：{value:g} {unit}')
                break

    for hazard, key in (('易燃液体', '易燃'), ('易燃固体', '固体_易燃')):
        if hazard in hazards:
            add_files(rules['flammability_mapping'][key], f'MSDS 第2章{hazard}参考')

    return cited_titles, hazards, reference_titles


def ambiguous_search_response(keyword, matches, search_type):
    return jsonify({
        'ambiguous': True,
        'keyword': keyword,
        'search_type': search_type,
        'candidates': process_results(matches[:10]),
        'has_more': len(matches) > 10
    })


def get_semantic_engine():
    """懒加载语义搜索引擎，避免服务启动时阻塞"""
    global semantic_engine

    if not SEMANTIC_SEARCH_AVAILABLE:
        return None

    if semantic_engine is False:
        return None

    if semantic_engine is None:
        try:
            semantic_engine = LocalSemanticSearchEngine(quiet=True)
        except Exception as e:
            print(f"⚠️  语义搜索初始化失败: {e}")
            semantic_engine = False
            return None

    return semantic_engine

def process_results(results):
    """处理查询结果，转换特殊类型"""
    if not results:
        return []
    
    processed = []
    for row in results:
        processed_row = {}
        for key, value in row.items():
            if isinstance(value, Decimal):
                processed_row[key] = float(value)
            elif value is None:
                processed_row[key] = None
            elif key == '图片JSON' and isinstance(value, str):
                # 解析JSON字符串
                try:
                    processed_row[key] = json.loads(value)
                except:
                    processed_row[key] = None
            else:
                processed_row[key] = value
        processed.append(processed_row)
    
    return processed

def extract_number_from_text(text, pattern=r'(\d+\.?\d*)'):
    """从文本中提取数值"""
    import re
    match = re.search(pattern, text)
    if match:
        try:
            return float(match.group(1))
        except:
            return None
    return None

def extract_transport_class(content):
    """兼容同行和分行的运输类别与海洋污染物字段。"""
    text = normalize('NFKC', content)
    class_match = re.search(
        r'^\s*(?:运输(?:主要)?危险类别|危险性类别|类别|Class)\s*:?\s*([1-9])(?:\.\d+)?(?!\d)',
        text, flags=re.MULTILINE | re.IGNORECASE,
    )
    marine_states = re.findall(
        r'^\s*(?:海洋污染物|Marine pollutant)(?:\s*\([^\n)]*\))?\s*:?\s*(是|否|无|yes|no)(?![\w])',
        text, flags=re.MULTILINE | re.IGNORECASE,
    )
    return class_match[1] if class_match else None, bool(
        marine_states and marine_states[-1].casefold() in ('是', 'yes')
    )

def extract_flash_point(content):
    """从第9章提取闪点"""
    import re
    patterns = [
        r'闪点[：:]\s*(-?\d+\.?\d*)\s*[℃°C]',
        r'闪点[：:]\s*(-?\d+\.?\d*)',
        r'Flash\s+point\s*[：:]?\s*(-?\d+\.?\d*)\s*[℃°C]'
    ]
    
    for pattern in patterns:
        match = re.search(pattern, content, re.IGNORECASE)
        if match:
            try:
                return float(match.group(1))
            except:
                pass
    return None

def extract_ld50(content):
    """从第11章提取LD50值（mg/kg）"""
    import re
    # 匹配格式：LD50 经口 - 大鼠 500 mg/kg
    patterns = [
        r'LD50\s*[经纬]*口[^>]*?(\d+\.?\d*)\s*mg/kg',
        r'急性经口毒性.*?LD50[^>]*?(\d+\.?\d*)\s*mg/kg',
        r'LD50.*?oral.*?(\d+\.?\d*)\s*mg/kg'
    ]
    
    for pattern in patterns:
        match = re.search(pattern, content, re.IGNORECASE | re.DOTALL)
        if match:
            try:
                return float(match.group(1))
            except:
                pass
    return None

def extract_aquatic_lc50(content):
    """从第12章提取对水生生物的LC50值（mg/L）"""
    import re
    patterns = [
        r'LC50.*?鱼.*?(\d+\.?\d*)\s*mg/L',
        r'对鱼类的急性毒性.*?LC50.*?(\d+\.?\d*)\s*mg/L',
        r'LC50.*?fish.*?(\d+\.?\d*)\s*mg/L'
    ]
    
    for pattern in patterns:
        match = re.search(pattern, content, re.IGNORECASE | re.DOTALL)
        if match:
            try:
                return float(match.group(1))
            except:
                pass
    return None

def get_clean_lines(text):
    """清洗章节文本，移除空行和无意义的编号行"""
    if not text:
        return []

    raw_lines = str(text).replace('\r', '\n').split('\n')
    lines = []
    for idx, raw_line in enumerate(raw_lines):
        line = re.sub(r'\s+', ' ', raw_line).strip()
        if not line:
            continue
        if re.fullmatch(r'[.。·•]+', line):
            continue
        # 跳过被OCR拆开的列表编号，例如单独一行的“1”下一行是“.”
        next_non_empty = ''
        for next_line in raw_lines[idx + 1:]:
            normalized = re.sub(r'\s+', ' ', next_line).strip()
            if normalized:
                next_non_empty = normalized
                break
        if re.fullmatch(r'\d+', line) and re.fullmatch(r'[.。．]+', next_non_empty):
            continue
        lines.append(line)
    return lines


def dedupe_keep_order(items):
    """去重但保持顺序"""
    seen = set()
    result = []
    for item in items:
        if not item:
            continue
        normalized = item.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def truncate_text(text, max_length=120):
    """截断文本，尽量保留完整语义"""
    if not text:
        return ''

    text = re.sub(r'\s+', ' ', str(text)).strip('；;，,。 ')
    if len(text) <= max_length:
        return text

    snippet = text[:max_length].rstrip('；;，,。 ')
    cut_points = [snippet.rfind(mark) for mark in ['；', '。', '，', '、', ';', ',']]
    cut_at = max(cut_points) if cut_points else -1

    if cut_at >= max_length // 2:
        snippet = snippet[:cut_at]

    return snippet.rstrip('；;，,。 ') + '...'


def join_fragments(fragments, max_length=150, separator='；'):
    """按长度限制拼接多个短句"""
    cleaned = []
    for fragment in dedupe_keep_order(fragments):
        fragment = fragment.strip('；;，,。 ')
        if fragment:
            cleaned.append(fragment)

    if not cleaned:
        return ''

    result = []
    for fragment in cleaned:
        candidate = separator.join(result + [fragment])
        if len(candidate) > max_length and result:
            break
        if len(fragment) > max_length and not result:
            return truncate_text(fragment, max_length)
        result.append(fragment)

    final_text = separator.join(result)
    if final_text and not final_text.endswith(('。', '！', '？')):
        final_text += '。'
    return final_text


def extract_block_after_heading(content, heading, stop_headings=None, stop_prefixes=None):
    """提取某个标题之后、下一个标题之前的文本块"""
    lines = get_clean_lines(content)
    if not lines:
        return []

    stop_headings = stop_headings or []
    stop_prefixes = stop_prefixes or []
    collecting = False
    block = []

    for line in lines:
        if not collecting:
            if line == heading or line.startswith(heading):
                collecting = True
            continue

        if line in stop_headings:
            break
        if any(line.startswith(prefix) for prefix in stop_prefixes):
            break

        block.append(line)

    return block


def extract_subsection_text(content, title, all_titles):
    """提取章节中某个子标题下的内容"""
    lines = get_clean_lines(content)
    if not lines:
        return ''

    collecting = False
    block = []
    title_set = set(all_titles)

    for line in lines:
        if not collecting:
            if line == title:
                collecting = True
            continue

        if line in title_set:
            break
        block.append(line)

    return join_fragments(block, max_length=90)


def strip_code_lines(lines, code_prefix):
    """移除 H/P 代码行，仅保留说明文本"""
    result = []
    pattern = re.compile(rf'^{re.escape(code_prefix)}\d+', re.IGNORECASE)

    for line in lines:
        if pattern.match(line):
            continue
        result.append(line)

    return result


def extract_signal_word_from_chapter(content):
    """提取第2章中的信号词"""
    lines = get_clean_lines(content)
    for idx, line in enumerate(lines):
        if line == '信号词' and idx + 1 < len(lines):
            return lines[idx + 1]

    match = re.search(r'信号词\s*(危险|警告)', content or '')
    if match:
        return match.group(1)

    return '危险'


def extract_hazard_statements_from_chapter(content):
    """提取第2章中的危险性说明"""
    statements = extract_block_after_heading(
        content,
        '危险性说明',
        stop_prefixes=['防范说明->', '危害描述->']
    )
    statements = strip_code_lines(statements, 'H')
    statements = dedupe_keep_order(statements)

    if statements:
        return statements[:4]

    overview_lines = extract_block_after_heading(
        content,
        '紧急情况概述',
        stop_headings=['GHS危险性类别', 'GHS标签要素', '危险性说明']
    )
    overview_text = ' '.join(overview_lines)
    if not overview_text:
        return []

    overview_parts = [
        part.strip()
        for part in re.split(r'[。；;]', overview_text)
        if part.strip()
    ]
    return overview_parts[:4]


def extract_label_value_map(content, labels):
    """从类似“标题 -> 下一行值”的章节结构中提取键值"""
    lines = get_clean_lines(content)
    values = {}
    label_set = set(labels)

    for idx, line in enumerate(lines):
        if line in label_set and line not in values:
            if idx + 1 < len(lines) and lines[idx + 1] not in label_set:
                values[line] = lines[idx + 1]

    return values


def extract_physical_summary(content):
    """提取第9章理化特性摘要"""
    fields = [
        ('外观与性状', '外观'),
        ('气味', '气味'),
        ('熔点/凝固点(℃)', '熔点'),
        ('初沸点和沸程(℃)', '沸点'),
        ('闪点(闭杯，℃)', '闪点'),
        ('相对密度(水=1)', '相对密度'),
        ('溶解性(mg/L)', '溶解性'),
        ('自燃温度(℃)', '引燃温度'),
    ]
    values = extract_label_value_map(content, [item[0] for item in fields])

    fragments = []
    for source_label, display_label in fields:
        value = values.get(source_label)
        if not value or value in ['无资料', '不适用', '无特殊气味']:
            if source_label != '气味':
                continue
        if value:
            if display_label == '外观':
                fragments.append(f'外观：{value}')
            else:
                fragments.append(f'{display_label}：{value}')

    return join_fragments(fragments, max_length=145)


def extract_prevention_summary(chapter2_content='', chapter7_content=''):
    """提取预防措施摘要"""
    prevention_lines = extract_block_after_heading(
        chapter2_content,
        '防范说明->预防措施',
        stop_prefixes=['防范说明->事故响应', '防范说明->安全储存', '防范说明->废弃处置', '危害描述->']
    )
    prevention_lines = strip_code_lines(prevention_lines, 'P')

    if prevention_lines:
        return join_fragments(prevention_lines[:5], max_length=170)

    operation_lines = extract_block_after_heading(
        chapter7_content,
        '操作注意事项',
        stop_headings=['储存注意事项']
    )
    return join_fragments(operation_lines[:5], max_length=170)


def extract_first_aid_summary(content):
    """提取第4章应急摘要"""
    titles = [
        '一般性建议',
        '眼睛接触',
        '皮肤接触',
        '食入',
        '吸入',
        '急救人员的防护',
        '对保护施救者的忠告',
        '对医生的特别提示',
    ]

    summary_parts = []
    for title in ['皮肤接触', '眼睛接触', '吸入', '食入']:
        text = extract_subsection_text(content, title, titles)
        if text:
            summary_parts.append(f'{title}：{truncate_text(text, 42)}')

    return join_fragments(summary_parts, max_length=210)


def extract_storage_disposal_summary(chapter7_content='', chapter13_content=''):
    """提取贮存与处置摘要"""
    storage_lines = extract_block_after_heading(
        chapter7_content,
        '储存注意事项'
    )

    disposal_lines = []
    chapter13_lines = get_clean_lines(chapter13_content)
    ignored_titles = {'废弃处置', '废弃化学品', '污染包装物', '废弃注意事项'}
    for line in chapter13_lines:
        if line in ignored_titles:
            continue
        disposal_lines.append(line)

    fragments = []
    fragments.extend(storage_lines[:4])
    fragments.extend(disposal_lines[:2])

    return join_fragments(fragments, max_length=180)


def extract_ppe_items(chapter8_content=''):
    """从第8章提取个体防护图标配置"""
    if not chapter8_content:
        return []

    titles = [
        '眼睛防护',
        '手部防护',
        '呼吸系统防护',
        '皮肤和身体防护',
    ]
    sections = {title: extract_subsection_text(chapter8_content, title, titles) for title in titles}

    items = []
    if sections.get('眼睛防护') and sections['眼睛防护'] != '无资料。':
        items.append({'key': 'goggles', 'label': '眼睛防护', 'icon': 'fa-glasses', 'hint': sections['眼睛防护']})
    if sections.get('呼吸系统防护') and sections['呼吸系统防护'] != '无资料。':
        items.append({'key': 'respirator', 'label': '呼吸防护', 'icon': 'fa-head-side-mask', 'hint': sections['呼吸系统防护']})

    body_text = sections.get('皮肤和身体防护', '')
    if body_text and body_text != '无资料。':
        if '防护服' in body_text or '工作服' in body_text or '身体防护' in body_text:
            items.append({'key': 'clothing', 'label': '防护服', 'icon': 'fa-user-shield', 'hint': body_text})
        if '靴' in body_text or '鞋' in body_text:
            items.append({'key': 'boots', 'label': '防护靴', 'icon': 'fa-shoe-prints', 'hint': body_text})

    if sections.get('手部防护') and sections['手部防护'] != '无资料。':
        items.append({'key': 'gloves', 'label': '防护手套', 'icon': 'fa-hand', 'hint': sections['手部防护']})

    return items[:5]


def build_label_data(basic_info, msds_chapters):
    """将MSDS章节整理为场所标签所需结构"""
    if not basic_info or not msds_chapters:
        return {'available': False}

    chapter_map = {}
    for chapter in msds_chapters:
        chapter_num = chapter.get('章节序号')
        if chapter_num is not None:
            chapter_map[int(chapter_num)] = chapter

    chapter2 = chapter_map.get(2, {})
    chapter4 = chapter_map.get(4, {})
    chapter7 = chapter_map.get(7, {})
    chapter8 = chapter_map.get(8, {})
    chapter9 = chapter_map.get(9, {})
    chapter13 = chapter_map.get(13, {})

    chapter2_content = chapter2.get('内容', '')
    chapter4_content = chapter4.get('内容', '')
    chapter7_content = chapter7.get('内容', '')
    chapter8_content = chapter8.get('内容', '')
    chapter9_content = chapter9.get('内容', '')
    chapter13_content = chapter13.get('内容', '')

    ghs_images = []
    raw_images = chapter2.get('图片JSON') or chapter2.get('图片') or []
    for image in raw_images:
        image_url = image.get('url')
        if not image_url:
            continue
        ghs_images.append({
            'url': f"/msds_json/{str(image_url).replace('\\', '/')}",
            'alt': image.get('alt') or 'GHS象形图'
        })

    hazard_statements = extract_hazard_statements_from_chapter(chapter2_content)
    physical_summary = extract_physical_summary(chapter9_content)
    prevention_summary = extract_prevention_summary(chapter2_content, chapter7_content)
    emergency_summary = extract_first_aid_summary(chapter4_content)
    storage_disposal_summary = extract_storage_disposal_summary(chapter7_content, chapter13_content)
    ppe_items = extract_ppe_items(chapter8_content)

    available = any([
        hazard_statements,
        physical_summary,
        prevention_summary,
        emergency_summary,
        storage_disposal_summary,
        ghs_images
    ])

    return {
        'available': available,
        'chemical_id': basic_info.get('编号'),
        'name': basic_info.get('中文名', ''),
        'cas': basic_info.get('CAS号', ''),
        'formula': basic_info.get('分子式', ''),
        'aliases': basic_info.get('所有别名', ''),
        'signal_word': extract_signal_word_from_chapter(chapter2_content),
        'hazard_statements': hazard_statements,
        'ghs_images': ghs_images,
        'physical_summary': physical_summary,
        'prevention_summary': prevention_summary,
        'emergency_summary': emergency_summary,
        'storage_disposal_summary': storage_disposal_summary,
        'ppe_items': ppe_items,
        'emergency_phone': '119 / 120',
        'reference_note': '请参阅化学品安全技术说明书'
    }

@app.route('/')
def index():
    """首页"""
    return render_template('index.html')

@app.route('/msds_json/<path:filename>')
def serve_msds_files(filename):
    """提供msds JSON文件夹中的文件（包括图片）"""
    import os
    from flask import send_from_directory
    msds_dir = os.path.join(os.path.dirname(__file__), 'msds_json')
    return send_from_directory(msds_dir, filename)

@app.route('/api/search', methods=['POST'])
def search():
    """搜索化学品"""
    data = get_json_object()
    if data is None:
        return jsonify({'error': '请求必须是JSON对象'}), 400

    keyword = data.get('keyword')
    if not isinstance(keyword, str):
        return jsonify({'error': '搜索关键词必须是文本'}), 400
    keyword = keyword.strip()
    debug_search_log(f"search:start keyword={keyword!r}")

    if not keyword:
        debug_search_log("search:empty-keyword")
        return jsonify({'error': '请输入搜索关键词'}), 400

    use_semantic = data.get('use_semantic', True)
    if not isinstance(use_semantic, bool):
        return jsonify({'error': 'use_semantic必须为布尔值'}), 400
    selected_chemical_id = data.get('chemical_id')
    if selected_chemical_id is not None and (
        isinstance(selected_chemical_id, bool)
        or not isinstance(selected_chemical_id, int)
        or selected_chemical_id < 1
    ):
        return jsonify({'error': 'chemical_id必须为正整数'}), 400

    try:
        conn = get_db_connection()
        debug_search_log("search:db-connected")
        cursor = conn.cursor()
        if selected_chemical_id is not None:
            cursor.execute("SELECT 编号 FROM 化学品 WHERE 编号 = %s", (selected_chemical_id,))
            selected_chemical = cursor.fetchone()
            if not selected_chemical:
                cursor.close()
                conn.close()
                return jsonify({'error': '化学品不存在'}), 404
            matches = [{'编号': selected_chemical['编号']}]
            search_type = 'selected'
        else:
            matches, search_type = find_chemical_matches(cursor, keyword)
            debug_search_log(f"search:{search_type}-matches count={len(matches)}")
        if len(matches) > 1:
            cursor.close()
            conn.close()
            return ambiguous_search_response(keyword, matches, search_type)
        result = {'编号': matches[0]['编号']} if matches else None

        # 如果模糊匹配也没找到，尝试提取关键词再匹配
        if not result:
            # 提取可能的化学品名称（去除常见后缀和停用词）
            import re
            # 先去除常见的查询词（包含MSDS相关的所有常见问题）
            clean_keyword = re.sub(
                r'(的危险性?|的毒性|的用途|的性质|的特性|的信息|的资料|的数据|'
                r'的泄露|的泄漏|的处理|的储存|的运输|的防护|的急救|的应急|'
                r'是什么|有什么|会不会|能不能|怎么办|如何|吗|？|\?|'
                r'危险性?|毒性|用途|性质|特性|信息|资料|数据|'
                r'泄露|泄漏|处理|储存|运输|防护|急救|应急|爆炸|燃烧)', 
                '', keyword
            ).strip()
            # 再去除单独的"的"、"是"等
            clean_keyword = re.sub(r'^(的|是|有|会|能)+', '', clean_keyword).strip()
            clean_keyword = re.sub(r'(的|是|有|会|能)+$', '', clean_keyword).strip()
            
            if clean_keyword and clean_keyword != keyword and len(clean_keyword) >= 2:
                print(f"🔍 提取关键词: '{keyword}' -> '{clean_keyword}'")
                matches, _ = find_chemical_matches(cursor, clean_keyword)
                if len(matches) > 1:
                    cursor.close()
                    conn.close()
                    return ambiguous_search_response(clean_keyword, matches, 'keyword_extraction')
                result = {'编号': matches[0]['编号']} if matches else None
                if result:
                    debug_search_log("search:keyword-extraction-hit")
                    search_type = 'keyword_extraction'

        if not result and use_semantic:
            semantic_instance = get_semantic_engine()
            debug_search_log(f"search:semantic-instance available={bool(semantic_instance)}")

            if semantic_instance:
                # 使用语义搜索（降低阈值，提高召回率）
                semantic_results = semantic_instance.search(keyword, top_k=3, threshold=0.3)
                debug_search_log(f"search:semantic-results count={len(semantic_results) if semantic_results else 0}")
                
                if semantic_results:
                    semantic_candidates = [
                        {
                            '编号': item['chemical_id'],
                            'CAS号': item.get('cas'),
                            '中文名': item.get('name'),
                            '英文名': item.get('english_name'),
                            '语义相似度': item.get('score')
                        }
                        for item in semantic_results
                    ]
                    cursor.close()
                    conn.close()
                    return ambiguous_search_response(keyword, semantic_candidates, 'semantic')
                else:
                    cursor.close()
                    conn.close()
                    return jsonify({
                        'error': '未找到该化学品',
                        'suggestion': '尝试使用化学品的中文名、英文名或CAS号搜索'
                    }), 404
            else:
                debug_search_log("search:semantic-instance unavailable")
                cursor.close()
                conn.close()
                return jsonify({
                    'error': '语义搜索未启用',
                    'message': '请先安装语义搜索依赖并构建索引',
                    'instructions': {
                        'install': 'pip install sentence-transformers scikit-learn',
                        'build': 'python build_semantic_index.py'
                    }
                }), 503

        if not result:
            cursor.close()
            conn.close()
            return jsonify({'error': '未找到该化学品'}), 404
        else:
            chemical_id = result['编号']
        debug_search_log(f"search:chemical-id {chemical_id}")
        
        # 获取化学品基本信息和别名
        cursor.execute("""
            SELECT 
                c.编号,
                c.CAS号,
                c.中文名,
                c.英文名,
                c.分子式,
                GROUP_CONCAT(a.别名 SEPARATOR '、') AS 所有别名
            FROM 化学品 c
            LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
            WHERE c.编号 = %s
            GROUP BY c.编号, c.CAS号, c.中文名, c.英文名, c.分子式
        """, (chemical_id,))
        
        basic_info = cursor.fetchone()
        debug_search_log(f"search:basic-info found={bool(basic_info)}")
        
        # 获取msds章节
        cursor.execute("""
            SELECT 
                s.章节序号,
                s.章节标题,
                s.内容,
                s.图片JSON,
                d.编制单位,
                d.编制依据,
                d.编制日期
            FROM msds文档 d
            JOIN msds章节 s ON d.编号 = s.文档编号
            WHERE d.化学品编号 = %s
            ORDER BY s.章节序号
        """, (chemical_id,))
        
        msds_chapters = cursor.fetchall()
        debug_search_log(f"search:msds-count {len(msds_chapters)}")
        
        cursor.close()
        conn.close()
        debug_search_log("search:db-closed")

        processed_chapters = process_results(msds_chapters)
        debug_search_log(f"search:processed-count {len(processed_chapters)}")
        
        # 分析查询意图，定位相关章节
        query_analysis = chapter_locator.analyze_query(keyword)
        debug_search_log(f"search:query-analysis targets={query_analysis.get('target_chapters')}")
        label_data = build_label_data(basic_info, processed_chapters)
        debug_search_log(f"search:label-available {label_data.get('available')}")
        
        return jsonify({
            'basic_info': basic_info,
            'msds_chapters': processed_chapters,
            'label_data': label_data,
            'search_type': search_type,  # 告诉前端使用了哪种搜索方式
            'query_analysis': query_analysis  # 智能章节定位信息
        })
    
    except Exception as e:
        debug_search_log(f"search:error {e}")
        return jsonify({'error': f'查询失败: {str(e)}'}), 500

@app.route('/api/list', methods=['GET'])
def list_chemicals():
    """获取化学品列表（支持分页和搜索）"""
    try:
        # 获取分页参数
        page_value = request.args.get('page', '1')
        limit_value = request.args.get('limit', '100')
        try:
            page = int(page_value)
            limit = int(limit_value)
        except (TypeError, ValueError):
            return jsonify({'error': 'page和limit必须是整数'}), 400
        keyword = request.args.get('keyword', '').strip()

        if page < 1:
            return jsonify({'error': 'page必须为正整数'}), 400
        if not 1 <= limit <= 500:
            return jsonify({'error': 'limit必须在1到500之间'}), 400
        
        # 计算偏移量
        offset = (page - 1) * limit
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # 构建查询条件
        where_clause = ""
        params = []
        
        if keyword:
            where_clause = """
                WHERE c.中文名 LIKE %s 
                   OR c.英文名 LIKE %s 
                   OR c.CAS号 LIKE %s
            """
            keyword_pattern = f'%{keyword}%'
            params = [keyword_pattern, keyword_pattern, keyword_pattern]
        
        # 查询总数
        count_sql = f"""
            SELECT COUNT(DISTINCT c.编号)
            FROM 化学品 c
            {where_clause}
        """
        cursor.execute(count_sql, params)
        total = cursor.fetchone()['COUNT(DISTINCT c.编号)']
        
        # 查询分页数据
        data_sql = f"""
            SELECT 
                c.编号,
                c.CAS号,
                c.中文名,
                c.英文名,
                COUNT(DISTINCT s.编号) AS 章节数
            FROM 化学品 c
            LEFT JOIN msds文档 m ON c.编号 = m.化学品编号
            LEFT JOIN msds章节 s ON m.编号 = s.文档编号
            {where_clause}
            GROUP BY c.编号, c.CAS号, c.中文名, c.英文名
            ORDER BY c.中文名
            LIMIT %s OFFSET %s
        """
        cursor.execute(data_sql, params + [limit, offset])
        
        chemicals = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        return jsonify({
            'chemicals': process_results(chemicals),
            'pagination': {
                'page': page,
                'limit': limit,
                'total': total,
                'total_pages': (total + limit - 1) // limit,
                'has_more': offset + len(chemicals) < total
            }
        })
    
    except Exception as e:
        return jsonify({'error': f'查询失败: {str(e)}'}), 500

@app.route('/api/import', methods=['POST'])
def import_json():
    """导入JSON格式的msds数据"""
    admin_error = require_admin()
    if admin_error:
        return admin_error

    try:
        # 检查是否有文件上传
        if 'file' not in request.files:
            return jsonify({'error': '没有上传文件'}), 400
        
        file = request.files['file']
        
        if file.filename == '':
            return jsonify({'error': '未选择文件'}), 400
        
        if not file.filename.endswith('.json'):
            return jsonify({'error': '只支持JSON文件'}), 400
        
        # 读取JSON数据
        try:
            json_data = json.load(file)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return jsonify({'error': '上传文件不是有效的UTF-8 JSON'}), 400
        
        # 验证JSON结构
        if (
            not isinstance(json_data, dict)
            or not isinstance(json_data.get('chemical_info'), dict)
            or not isinstance(json_data.get('msds_chapters'), list)
        ):
            return jsonify({'error': 'JSON格式不正确'}), 400
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # 开始事务
            conn.begin()
            
            chem_info = json_data['chemical_info']
            msds_meta = json_data.get('msds_meta', {})
            aliases = json_data.get('aliases', [])
            chapters = json_data['msds_chapters']
            
            # 1. 检查化学品是否已存在
            cas_number = chem_info.get('CAS号')
            cursor.execute("SELECT 编号 FROM 化学品 WHERE CAS号 = %s", (cas_number,))
            existing = cursor.fetchone()
            
            if existing:
                chemical_id = existing['编号']
                # 更新化学品信息
                cursor.execute("""
                    UPDATE 化学品 
                    SET 中文名 = %s, 英文名 = %s, 分子式 = %s, EC编号 = %s
                    WHERE 编号 = %s
                """, (
                    chem_info.get('中文名'),
                    chem_info.get('英文名'),
                    chem_info.get('分子式'),
                    chem_info.get('EC编号'),
                    chemical_id
                ))
            else:
                # 插入新化学品
                cursor.execute("""
                    INSERT INTO 化学品 (CAS号, 中文名, 英文名, 分子式, EC编号)
                    VALUES (%s, %s, %s, %s, %s)
                """, (
                    cas_number,
                    chem_info.get('中文名'),
                    chem_info.get('英文名'),
                    chem_info.get('分子式'),
                    chem_info.get('EC编号')
                ))
                chemical_id = cursor.lastrowid
            
            # 2. 处理别名（先删除旧的）
            cursor.execute("DELETE FROM 化学品别名 WHERE 化学品编号 = %s", (chemical_id,))
            
            for alias in aliases:
                if alias and alias.strip():
                    cursor.execute("""
                        INSERT INTO 化学品别名 (化学品编号, 别名)
                        VALUES (%s, %s)
                    """, (chemical_id, alias.strip()))
            
            # 3. 处理msds文档
            cursor.execute("SELECT 编号 FROM msds文档 WHERE 化学品编号 = %s", (chemical_id,))
            msds_doc = cursor.fetchone()
            
            if msds_doc:
                msds_doc_id = msds_doc['编号']
                # 更新msds文档
                cursor.execute("""
                    UPDATE msds文档 
                    SET 编制单位 = %s, 编制日期 = %s, 编制依据 = %s
                    WHERE 编号 = %s
                """, (
                    msds_meta.get('编制单位'),
                    msds_meta.get('编制日期'),
                    msds_meta.get('编制依据'),
                    msds_doc_id
                ))
                
                # 删除旧的章节
                cursor.execute("DELETE FROM msds章节 WHERE 文档编号 = %s", (msds_doc_id,))
            else:
                # 插入新msds文档
                cursor.execute("""
                    INSERT INTO msds文档 (化学品编号, 编制单位, 编制日期, 编制依据)
                    VALUES (%s, %s, %s, %s)
                """, (
                    chemical_id,
                    msds_meta.get('编制单位'),
                    msds_meta.get('编制日期'),
                    msds_meta.get('编制依据')
                ))
                msds_doc_id = cursor.lastrowid
            
            # 4. 插入msds章节
            for chapter in chapters:
                # 处理图片数据
                images_json = None
                if '图片' in chapter and chapter['图片']:
                    images_json = json.dumps(chapter['图片'], ensure_ascii=False)
                
                cursor.execute("""
                    INSERT INTO msds章节 (文档编号, 章节序号, 章节标题, 内容, 图片JSON)
                    VALUES (%s, %s, %s, %s, %s)
                """, (
                    msds_doc_id,
                    chapter['章节序号'],
                    chapter['章节标题'],
                    chapter['内容'],
                    images_json
                ))
            
            # 提交事务
            conn.commit()
            
            cursor.close()
            conn.close()
            
            return jsonify({
                'success': True,
                'message': f'成功导入化学品: {chem_info.get("中文名")}',
                'data': {
                    '化学品ID': chemical_id,
                    '化学品名称': chem_info.get('中文名'),
                    'CAS号': cas_number,
                    '章节数': len(chapters),
                    '别名数': len(aliases)
                }
            })
            
        except Exception as e:
            # 回滚事务
            conn.rollback()
            cursor.close()
            conn.close()
            raise e
            
    except Exception as e:
        return jsonify({'error': f'导入失败: {str(e)}'}), 500

@app.route('/api/delete', methods=['POST'])
def delete_chemical():
    """删除化学品及其所有相关数据"""
    admin_error = require_admin()
    if admin_error:
        return admin_error

    try:
        data = get_json_object()
        if data is None:
            return jsonify({'error': '请求必须是JSON对象'}), 400
        chemical_id = data.get('chemical_id')
        
        if isinstance(chemical_id, bool) or not isinstance(chemical_id, int) or chemical_id < 1:
            return jsonify({'error': '化学品ID必须为正整数'}), 400
        
        conn = get_db_connection()
        cursor = conn.cursor()
        
        try:
            # 获取化学品信息（用于返回消息）
            cursor.execute("""
                SELECT 中文名, CAS号 
                FROM 化学品 
                WHERE 编号 = %s
            """, (chemical_id,))
            
            chemical = cursor.fetchone()
            
            if not chemical:
                cursor.close()
                conn.close()
                return jsonify({'error': '化学品不存在'}), 404
            
            chemical_name = chemical['中文名']
            cas_number = chemical['CAS号']
            
            # 删除化学品（外键级联会自动删除别名、msds文档和章节）
            cursor.execute("DELETE FROM 化学品 WHERE 编号 = %s", (chemical_id,))
            
            conn.commit()
            cursor.close()
            conn.close()
            
            return jsonify({
                'success': True,
                'message': f'成功删除化学品: {chemical_name}',
                'data': {
                    '化学品名称': chemical_name,
                    'CAS号': cas_number
                }
            })
            
        except Exception as e:
            conn.rollback()
            cursor.close()
            conn.close()
            raise e
            
    except Exception as e:
        return jsonify({'error': f'删除失败: {str(e)}'}), 500

@app.route('/api/autocomplete', methods=['GET'])
def autocomplete():
    """自动补全API - 根据关键词返回候选化学品列表"""
    keyword = request.args.get('keyword', '').strip()
    
    if not keyword:
        return jsonify({'suggestions': []})
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # 搜索化学品（支持中文名、英文名、CAS号、别名模糊匹配）
        cursor.execute("""
            SELECT DISTINCT 
                c.编号,
                c.CAS号,
                c.中文名,
                c.英文名
            FROM 化学品 c
            LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
            WHERE c.中文名 LIKE %s
               OR c.英文名 LIKE %s
               OR c.CAS号 LIKE %s
               OR a.别名 LIKE %s
            ORDER BY 
                CASE 
                    WHEN c.中文名 = %s THEN 1
                    WHEN c.中文名 LIKE %s THEN 2
                    WHEN c.CAS号 = %s THEN 3
                    WHEN c.CAS号 LIKE %s THEN 4
                    ELSE 5
                END,
                c.中文名
            LIMIT 10
        """, (
            f'%{keyword}%', f'%{keyword}%', f'%{keyword}%', f'%{keyword}%',
            keyword, f'{keyword}%', keyword, f'{keyword}%'
        ))
        
        suggestions = cursor.fetchall()
        
        cursor.close()
        conn.close()
        
        return jsonify({'suggestions': process_results(suggestions)})
    
    except Exception as e:
        return jsonify({'error': f'查询失败: {str(e)}'}), 500

@app.route('/api/semantic-search', methods=['POST'])
def semantic_search():
    """语义搜索API - 支持自然语言查询"""
    data = get_json_object()
    if data is None:
        return jsonify({'error': '请求必须是JSON对象'}), 400

    query = data.get('query')
    if not isinstance(query, str) or not query.strip():
        return jsonify({'error': '请输入搜索查询'}), 400
    query = query.strip()
    top_k = data.get('top_k', 10)
    threshold = data.get('threshold', 0.3)
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 50:
        return jsonify({'error': 'top_k必须是1到50之间的整数'}), 400
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        return jsonify({'error': 'threshold必须在0到1之间'}), 400

    semantic_instance = get_semantic_engine()
    if not semantic_instance:
        return jsonify({
            'error': '语义搜索未启用',
            'message': '请先安装依赖并构建索引',
            'instructions': {
                'install': 'pip install sentence-transformers scikit-learn',
                'build': 'python build_semantic_index.py'
            }
        }), 503
    
    try:
        # 执行语义搜索
        results = semantic_instance.search(query, top_k=top_k, threshold=threshold)
        
        # 如果找到结果，获取完整的化学品信息
        if results:
            conn = get_db_connection()
            cursor = conn.cursor()
            
            detailed_results = []
            for result in results:
                chemical_id = result['chemical_id']
                
                # 获取完整信息
                cursor.execute("""
                    SELECT 
                        c.编号,
                        c.CAS号,
                        c.中文名,
                        c.英文名,
                        c.分子式,
                        GROUP_CONCAT(a.别名 SEPARATOR '、') AS 所有别名
                    FROM 化学品 c
                    LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
                    WHERE c.编号 = %s
                    GROUP BY c.编号, c.CAS号, c.中文名, c.英文名, c.分子式
                """, (chemical_id,))
                
                chem_info = cursor.fetchone()
                if chem_info:
                    chem_info['semantic_score'] = result['score']
                    detailed_results.append(chem_info)
            
            cursor.close()
            conn.close()
            
            return jsonify({
                'success': True,
                'query': query,
                'total': len(detailed_results),
                'results': detailed_results,
                'search_type': 'semantic'
            })
        else:
            return jsonify({
                'success': True,
                'query': query,
                'total': 0,
                'results': [],
                'message': '未找到相关化学品'
            })
    
    except Exception as e:
        return jsonify({'error': f'搜索失败: {str(e)}'}), 500

@app.route('/api/semantic-status', methods=['GET'])
def semantic_status():
    """检查语义搜索状态"""
    semantic_instance = get_semantic_engine()
    if semantic_instance:
        stats = semantic_instance.get_stats()
        return jsonify({
            'enabled': True,
            'stats': stats
        })
    else:
        return jsonify({
            'enabled': False,
            'message': '语义搜索未启用',
            'instructions': {
                'install': 'pip install sentence-transformers scikit-learn',
                'build_index': 'python build_semantic_index.py'
            }
        })

def regulation_file_urls(filepath):
    file_url = url_for('serve_library_regulation', filepath=filepath)
    preview_url = file_url if Path(filepath).suffix.lower() == '.pdf' else url_for(
        'preview_word_document', filepath=filepath
    )
    return {
        'view_url': file_url,
        'preview_url': preview_url,
        'download_url': url_for('serve_library_regulation', filepath=filepath, download=1),
    }


@app.route('/api/regulations/<int:chemical_id>', methods=['GET'])
def get_regulations(chemical_id):
    """查询统一法规目录内与化学品相关的文件。"""
    start_regulation_refresh()
    try:
        with get_db_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                'SELECT 编号, CAS号, 中文名, 英文名 FROM 化学品 WHERE 编号 = %s',
                (chemical_id,),
            )
            chemical = cursor.fetchone()
            if not chemical:
                return jsonify({'error': '化学品不存在'}), 404

            cursor.execute(
                'SELECT 别名 FROM 化学品别名 WHERE 化学品编号 = %s',
                (chemical_id,),
            )
            names = [chemical['中文名'], chemical['英文名'], *(row['别名'] for row in cursor.fetchall())]
            cursor.execute("""
                SELECT s.章节序号, s.内容
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s AND s.章节序号 IN (2, 9, 11, 12, 14, 15)
                ORDER BY d.编号, s.章节序号
            """, (chemical_id,))
            chapters = {}
            for chapter in cursor.fetchall():
                chapters.setdefault(chapter['章节序号'], chapter['内容'] or '')

        names = dedupe_keep_order(
            part for value in names for part in re.split(r'[|；;、]', value or '')
        )
        citations, hazards, references = regulation_match_context(chapters)
        matches = regulation_library.search(
            cas_number=chemical['CAS号'],
            names=names,
            cited_titles=citations,
            hazards=hazards,
            reference_titles=references,
        )
        regulations = []
        by_category = {}
        for match in matches:
            regulation = {**match, **regulation_file_urls(match['file'])}
            regulations.append(regulation)
            by_category.setdefault(match['category'], []).append(regulation)
        return jsonify({
            'chemical': process_results([chemical])[0],
            'total': len(regulations),
            'regulations': regulations,
            'by_category': by_category,
        })
    except Exception:
        app.logger.exception('获取法规失败')
        return jsonify({'error': '获取法规失败'}), 500


@app.route('/regulation-pdf/<path:filepath>')
def serve_regulation_pdf(filepath):
    """兼容旧法规 PDF 链接。"""
    if filepath == '国家标准/固体化学品的可燃性测定方法.pdf':
        filepath = '行业标准/固体化学品的可燃性测定方法.pdf'
    return send_regulation_file(f'化学品法规pdf/{filepath}', {'.pdf'})


@app.route('/regulation-word/<path:filepath>')
def serve_regulation_word(filepath):
    """兼容旧 Word 法规下载链接。"""
    return send_regulation_file(f'安全生产条例/{filepath}', {'.doc', '.docx'}, as_attachment=True)


@app.route('/regulation-file/<path:filepath>')
def serve_library_regulation(filepath):
    return send_regulation_file(filepath, {'.pdf', '.doc', '.docx'})


def send_regulation_file(filepath, extensions, as_attachment=False):
    source = regulation_library.resolve(filepath)
    if source is None or source.suffix.lower() not in extensions:
        abort(404)
    return send_file(source, as_attachment=as_attachment or request.args.get('download') == '1')


@app.route('/api/regulation-files', methods=['GET'])
def list_regulation_files():
    """递归列出条例目录的 PDF、DOC 和 DOCX。"""
    try:
        page = int(request.args.get('page', '1'))
        per_page = int(request.args.get('per_page', '25'))
    except (TypeError, ValueError):
        return jsonify({'error': 'page和per_page必须是整数'}), 400

    if page < 1:
        return jsonify({'error': 'page必须为正整数'}), 400
    if not 1 <= per_page <= 100:
        return jsonify({'error': 'per_page必须在1到100之间'}), 400

    file_format = request.args.get('format', 'all').strip().lower()
    if file_format not in {'all', 'pdf', 'doc', 'docx'}:
        return jsonify({'error': 'format只支持all、pdf、doc、docx'}), 400

    keyword = request.args.get('keyword', '').strip().casefold()
    start_regulation_refresh()
    all_files = regulation_library.list_files()
    format_counts = {'pdf': 0, 'doc': 0, 'docx': 0}
    for item in all_files:
        format_counts[item['format']] += 1
    files = [
        item for item in all_files
        if (file_format == 'all' or item['format'] == file_format)
        and keyword in item['file'].casefold()
    ]
    files.sort(key=lambda item: (item['name'].casefold(), item['file']))
    total = len(files)
    total_pages = (total + per_page - 1) // per_page
    offset = (page - 1) * per_page

    page_files = []
    for item in files[offset:offset + per_page]:
        path = Path(item['file'])
        page_files.append({
            'title': item['title'],
            'name': path.name,
            'format': item['format'],
            'source': path.parent.as_posix() if path.parent.parts else '条例',
            'relative_path': item['file'],
            **regulation_file_urls(item['file']),
        })

    return jsonify({
        'files': page_files,
        'pagination': {
            'page': page,
            'per_page': per_page,
            'total': total,
            'total_pages': total_pages,
            'has_previous': page > 1,
            'has_next': offset + per_page < total
        },
        'format_counts': format_counts
    })


@lru_cache(maxsize=4)
def convert_word_document_to_pdf(source_path, modified_time, file_size):
    """使用 WPS 只读转换 Word 文件，供 PDF.js 预览。"""
    if os.name != 'nt':
        raise RuntimeError('Word文档在线预览需要Windows和已安装的WPS')

    script = Path(__file__).with_name('preview_word_document.ps1')
    if not script.is_file():
        raise FileNotFoundError(f'缺少Word预览脚本: {script.name}')

    with tempfile.TemporaryDirectory(prefix='chemical_document_preview_') as temporary_directory:
        preview_path = Path(temporary_directory) / 'preview.pdf'
        result = subprocess.run(
            [
                'powershell.exe', '-NoProfile', '-STA', '-ExecutionPolicy', 'Bypass',
                '-File', str(script),
                '-SourcePath', source_path,
                '-OutputPath', str(preview_path)
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=120
        )
        if result.returncode != 0 or not preview_path.is_file() or preview_path.stat().st_size == 0:
            detail = result.stderr.strip() or result.stdout.strip() or 'WPS未生成预览文件'
            raise RuntimeError(detail[-1000:])
        return preview_path.read_bytes()


@app.route('/api/regulation-file-preview/<path:filepath>', methods=['GET'])
def preview_word_document(filepath):
    """将 DOC/DOCX 转成临时 PDF 并以内嵌方式预览。"""
    if os.path.splitext(filepath)[1].lower() not in ('.doc', '.docx'):
        return jsonify({'error': '只支持DOC和DOCX预览'}), 404

    source_path = regulation_library.resolve(filepath)
    if source_path is None:
        source_path = regulation_library.resolve(f'安全生产条例/{filepath}')
    if source_path is None:
        return jsonify({'error': 'Word文件未找到'}), 404

    try:
        stat = source_path.stat()
        with regulation_library.word_lock:
            pdf_bytes = convert_word_document_to_pdf(
                str(source_path), stat.st_mtime_ns, stat.st_size
            )
        return send_file(
            BytesIO(pdf_bytes),
            mimetype='application/pdf',
            download_name=f'{source_path.stem}.pdf',
            conditional=False
        )
    except Exception as error:
        return jsonify({'error': f'Word预览生成失败: {error}'}), 500

@app.route('/pdf/<path:filename>')
def serve_pdf(filename):
    """兼容旧名录 PDF 链接。"""
    return send_regulation_file(filename, {'.pdf'})

@app.route('/agreement-pdf/<path:filename>')
def serve_agreement_pdf(filename):
    """提供协议PDF文件访问"""
    try:
        agreement_folder = os.path.join(os.path.dirname(__file__), '协议pdf')
        return send_from_directory(
            agreement_folder, filename,
            as_attachment=request.args.get('download') == '1'
        )
    except FileNotFoundError:
        return jsonify({'error': '协议文件未找到'}), 404

@app.route('/api/search-multiple', methods=['POST'])
def search_multiple():
    """多化学品查询接口（通过化学品ID）"""
    data = get_json_object()
    if data is None:
        return jsonify({'error': '请求必须是JSON对象'}), 400
    chemical_ids = data.get('chemical_ids')
    
    if not isinstance(chemical_ids, list) or not chemical_ids:
        return jsonify({'error': '请提供化学品ID列表'}), 400
    if any(isinstance(chemical_id, bool) or not isinstance(chemical_id, int) or chemical_id < 1 for chemical_id in chemical_ids):
        return jsonify({'error': '化学品ID列表只能包含正整数'}), 400
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        chemicals = []
        
        for chemical_id in chemical_ids:
            # 获取化学品基本信息
            cursor.execute("""
                SELECT 
                    c.编号,
                    c.CAS号,
                    c.中文名,
                    c.英文名,
                    c.分子式,
                    GROUP_CONCAT(a.别名 SEPARATOR '、') AS 所有别名
                FROM 化学品 c
                LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
                WHERE c.编号 = %s
                GROUP BY c.编号, c.CAS号, c.中文名, c.英文名, c.分子式
            """, (chemical_id,))
            
            basic_info = cursor.fetchone()
            
            if not basic_info:
                continue
            
            # 获取所有msds章节
            cursor.execute("""
                SELECT 
                    s.章节序号,
                    s.章节标题,
                    s.内容,
                    s.图片JSON
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s
                ORDER BY s.章节序号
            """, (chemical_id,))
            
            msds_chapters = cursor.fetchall()
            
            chemicals.append({
                'basic_info': basic_info,
                'msds_chapters': process_results(msds_chapters),
                'found': True
            })
        
        cursor.close()
        conn.close()
        
        return jsonify({
            'chemicals': chemicals
        })
    
    except Exception as e:
        return jsonify({'error': f'查询失败: {str(e)}'}), 500

@app.route('/api/compatibility-check', methods=['POST'])
def check_compatibility():
    """多化学品共存禁忌分析接口"""
    import re
    
    data = get_json_object()
    if data is None:
        return jsonify({'error': '请求必须是JSON对象'}), 400
    chemical_ids = data.get('chemical_ids')
    
    if not isinstance(chemical_ids, list) or len(chemical_ids) < 2:
        return jsonify({'error': '至少需要2个化学品进行共存分析'}), 400
    if any(isinstance(chemical_id, bool) or not isinstance(chemical_id, int) or chemical_id < 1 for chemical_id in chemical_ids):
        return jsonify({'error': '化学品ID列表只能包含正整数'}), 400
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        chemical_data = []
        
        # 获取每个化学品的信息
        for chem_id in chemical_ids:
            # 获取基本信息
            cursor.execute("""
                SELECT 
                    c.编号, c.CAS号, c.中文名, c.英文名, c.分子式,
                    GROUP_CONCAT(a.别名 SEPARATOR '、') AS 所有别名
                FROM 化学品 c
                LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
                WHERE c.编号 = %s
                GROUP BY c.编号, c.CAS号, c.中文名, c.英文名, c.分子式
            """, (chem_id,))
            
            basic_info = cursor.fetchone()
            
            if not basic_info:
                continue
            
            # 获取第10章
            cursor.execute("""
                SELECT s.内容
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s AND s.章节序号 = 10
            """, (chem_id,))
            
            chapter10 = cursor.fetchone()
            chapter10_content = chapter10['内容'] if chapter10 else ''
            
            # 获取第2章
            cursor.execute("""
                SELECT s.内容
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s AND s.章节序号 = 2
            """, (chem_id,))
            
            chapter2 = cursor.fetchone()
            chapter2_content = chapter2['内容'] if chapter2 else ''
            
            # 提取不相容物质
            incompatible = extract_incompatible_substances(chapter10_content)
            
            # 提取GHS分类
            ghs_categories = extract_ghs_categories(chapter2_content)
            
            chemical_data.append({
                'id': basic_info['编号'],
                'name': basic_info['中文名'],
                'english_name': basic_info['英文名'],
                'cas': basic_info['CAS号'],
                'aliases': basic_info.get('所有别名', ''),
                'incompatible': incompatible,
                'ghs_categories': ghs_categories
            })
        
        cursor.close()
        conn.close()
        
        # 进行共存分析
        conflicts = []
        warnings = []
        
        for i, chem1 in enumerate(chemical_data):
            for chem2 in chemical_data[i+1:]:
                # 检查chem1的不相容列表是否包含chem2
                for incompatible_substance in chem1['incompatible']:
                    if match_substance_name(
                        incompatible_substance,
                        chem2['name'],
                        chem2['english_name'],
                        chem2['cas'],
                        chem2['aliases']
                    ):
                        conflicts.append({
                            'chemical_1': chem1['name'],
                            'chemical_2': chem2['name'],
                            'reason': f"{chem1['name']}的msds显示与{incompatible_substance}不相容",
                            'severity': 'high'
                        })
                
                # 检查chem2的不相容列表是否包含chem1
                for incompatible_substance in chem2['incompatible']:
                    if match_substance_name(
                        incompatible_substance,
                        chem1['name'],
                        chem1['english_name'],
                        chem1['cas'],
                        chem1['aliases']
                    ):
                        conflicts.append({
                            'chemical_1': chem2['name'],
                            'chemical_2': chem1['name'],
                            'reason': f"{chem2['name']}的msds显示与{incompatible_substance}不相容",
                            'severity': 'high'
                        })
                
                # GHS分类风险警告
                chem1_categories = set(chem1['ghs_categories'])
                chem2_categories = set(chem2['ghs_categories'])
                
                # 易燃 + 氧化性 = 高风险
                if (('易燃液体' in chem1_categories or '易燃气体' in chem1_categories) and 
                    ('氧化性液体' in chem2_categories or '氧化性固体' in chem2_categories or '氧化性气体' in chem2_categories)):
                    warnings.append({
                        'type': 'high_risk_combination',
                        'message': f"{chem1['name']}（易燃）与{chem2['name']}（氧化性）混合存在极高风险",
                        'severity': 'high'
                    })
                elif (('易燃液体' in chem2_categories or '易燃气体' in chem2_categories) and 
                      ('氧化性液体' in chem1_categories or '氧化性固体' in chem1_categories or '氧化性气体' in chem1_categories)):
                    warnings.append({
                        'type': 'high_risk_combination',
                        'message': f"{chem2['name']}（易燃）与{chem1['name']}（氧化性）混合存在极高风险",
                        'severity': 'high'
                    })
                
                # 多个易燃物质
                if (('易燃液体' in chem1_categories or '易燃气体' in chem1_categories) and 
                    ('易燃液体' in chem2_categories or '易燃气体' in chem2_categories)):
                    warnings.append({
                        'type': 'flammable_combination',
                        'message': f"{chem1['name']}和{chem2['name']}均为易燃物质，需加强防火措施",
                        'severity': 'medium'
                    })
        
        # 评估危害等级
        risk_score = len(conflicts) * 10 + sum(8 if w['severity'] == 'high' else 3 for w in warnings)
        
        if risk_score >= 20:
            hazard_level, hazard_desc = 'extreme', '极高风险'
        elif risk_score >= 10:
            hazard_level, hazard_desc = 'high', '高风险'
        elif risk_score >= 5:
            hazard_level, hazard_desc = 'medium', '中等风险'
        else:
            hazard_level, hazard_desc = 'low', '低风险'
        
        return jsonify({
            'chemicals': chemical_data,
            'conflicts': conflicts,
            'warnings': warnings,
            'safe': len(conflicts) == 0,
            'hazard_level': hazard_level,
            'hazard_description': hazard_desc,
            'risk_score': risk_score
        })
    
    except Exception as e:
        return jsonify({'error': f'分析失败: {str(e)}'}), 500

def extract_incompatible_substances(content):
    """从第10章内容中提取不相容物质"""
    if not content:
        return []
    
    import re
    incompatible = []
    lines = content.split('\n')
    
    # 方法1：匹配"禁配物"或"不相容物质"关键词，提取下一行或同一行的内容
    for i, line in enumerate(lines):
        line = line.strip()
        
        # 检查是否是关键词行
        if re.search(r'禁配物|不相容[的]?物质|应避免[与]?接触[的]?物质', line, re.IGNORECASE):
            # 尝试从当前行提取（如果有冒号）
            match = re.search(r'[：:]\s*(.+)', line)
            if match:
                substances_str = match.group(1).strip()
            # 或者从下一行提取
            elif i + 1 < len(lines):
                substances_str = lines[i + 1].strip()
            else:
                continue
            
            # 分割物质名称
            if substances_str:
                substances = re.split(r'[、,，;；/和与]+', substances_str)
                for substance in substances:
                    substance = substance.strip()
                    substance = re.sub(r'[。，,;；]$', '', substance)  # 移除末尾标点
                    if substance and len(substance) > 1 and substance not in ['无', '未明确', '无数据']:
                        incompatible.append(substance)
    
    # 方法2：直接匹配模式（兼容性匹配）
    patterns = [
        r'禁配物[：:]\s*(.+?)(?:\n|$)',
        r'不相容[的]?物质[：:]\s*(.+?)(?:\n|$)',
    ]
    
    for pattern in patterns:
        matches = re.findall(pattern, content, re.IGNORECASE | re.MULTILINE | re.DOTALL)
        for match in matches:
            match = match.strip()
            if match:
                substances = re.split(r'[、,，;；/和与]+', match)
                for substance in substances:
                    substance = substance.strip()
                    substance = re.sub(r'[。，,;；]$', '', substance)
                    if substance and len(substance) > 1 and substance not in ['无', '未明确', '无数据']:
                        incompatible.append(substance)
    
    return list(set(incompatible))  # 去重

def extract_ghs_categories(content):
    """从第2章提取GHS分类"""
    if not content:
        return []
    
    import re
    categories = []
    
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
            categories.append(keyword)
    
    return categories

def match_substance_name(substance, chemical_name, chemical_english, cas_number, aliases):
    """匹配物质名称到化学品"""
    # 精确匹配
    if substance == chemical_name or substance == chemical_english or substance == cas_number:
        return True
    
    # 包含匹配
    if substance in chemical_name or substance in chemical_english:
        return True
    
    # 别名匹配
    if aliases:
        for alias in aliases.split('、'):
            if substance in alias or alias in substance:
                return True
    
    return False

@app.route('/api/compatibility-ai', methods=['POST'])
def check_compatibility_ai():
    """AI驱动的化学品共存禁忌分析"""
    data = get_json_object()
    if data is None:
        return jsonify({'error': '请求必须是JSON对象'}), 400
    chemical_ids = data.get('chemical_ids')
    
    if not isinstance(chemical_ids, list) or len(chemical_ids) < 2:
        return jsonify({'error': '至少需要2个化学品进行AI分析'}), 400
    if any(isinstance(chemical_id, bool) or not isinstance(chemical_id, int) or chemical_id < 1 for chemical_id in chemical_ids):
        return jsonify({'error': '化学品ID列表只能包含正整数'}), 400
    
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        chemicals_data = []
        
        # 获取每个化学品的详细信息
        for chem_id in chemical_ids:
            # 基本信息
            cursor.execute("""
                SELECT 
                    c.编号, c.CAS号, c.中文名, c.英文名, c.分子式,
                    GROUP_CONCAT(a.别名 SEPARATOR '、') AS 所有别名
                FROM 化学品 c
                LEFT JOIN 化学品别名 a ON c.编号 = a.化学品编号
                WHERE c.编号 = %s
                GROUP BY c.编号, c.CAS号, c.中文名, c.英文名, c.分子式
            """, (chem_id,))
            
            basic_info = cursor.fetchone()
            if not basic_info:
                continue
            
            # 获取第2章（危险性概述）
            cursor.execute("""
                SELECT s.内容
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s AND s.章节序号 = 2
            """, (chem_id,))
            chapter2 = cursor.fetchone()
            chapter2_content = chapter2['内容'] if chapter2 else ''
            
            # 获取第10章（稳定性和反应性）
            cursor.execute("""
                SELECT s.内容
                FROM msds文档 d
                JOIN msds章节 s ON d.编号 = s.文档编号
                WHERE d.化学品编号 = %s AND s.章节序号 = 10
            """, (chem_id,))
            chapter10 = cursor.fetchone()
            chapter10_content = chapter10['内容'] if chapter10 else ''
            
            # 提取不相容物质和GHS分类
            incompatible = extract_incompatible_substances(chapter10_content)
            ghs_categories = extract_ghs_categories(chapter2_content)
            
            chemicals_data.append({
                'id': basic_info['编号'],
                'name': basic_info['中文名'],
                'cas': basic_info['CAS号'],
                'formula': basic_info['分子式'],
                'aliases': basic_info.get('所有别名', ''),
                'incompatible': incompatible,
                'ghs_categories': ghs_categories,
                'chapter2_summary': extract_chapter_summary(chapter2_content, 300),
                'chapter10_summary': extract_chapter_summary(chapter10_content, 300)
            })
        
        cursor.close()
        conn.close()
        
        if len(chemicals_data) < 2:
            return jsonify({'error': '未找到足够的化学品数据'}), 400
        
        # 调用AI分析
        ai_result = analyze_compatibility_with_ai(chemicals_data)
        
        if not ai_result['success']:
            return jsonify({'error': ai_result['error']}), 500
        
        return jsonify({
            'success': True,
            'report': ai_result['report'],
            'usage': ai_result.get('usage', {}),
            'chemicals': [{'id': c['id'], 'name': c['name'], 'cas': c['cas']} for c in chemicals_data]
        })
    
    except Exception as e:
        return jsonify({'error': f'AI分析失败: {str(e)}'}), 500

if __name__ == '__main__':
    debug = os.environ.get('FLASK_DEBUG', '').strip().lower() in ('1', 'true', 'yes')
    port = int(os.environ.get('PORT', '5002'))
    print("[*] 易链危化品智能查询系统")
    print(f"[*] 访问地址: http://localhost:{port}")
    if not debug or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        start_regulation_refresh()
    app.run(host='0.0.0.0', port=port, debug=debug)


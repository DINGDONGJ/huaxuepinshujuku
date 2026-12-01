"""Build the searchable index for DOC and DOCX safety regulations."""

import json

from regulation_content_indexer import RegulationContentIndexer


if __name__ == '__main__':
    indexer = RegulationContentIndexer()
    print(json.dumps(indexer.build_word_index(), ensure_ascii=False, indent=2))

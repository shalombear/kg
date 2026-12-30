import re
import sqlite3
from pathlib import Path
import json
from time import sleep
from urllib.parse import unquote

import keyring
import requests
from neo4j import GraphDatabase
from selectolax.lexbor import LexborHTMLParser
from libzim.reader import Archive

projects = Path(__file__).resolve().parent.parent
zim_path = projects / 'data' / 'wiki' / 'wikipedia_en_all_nopic_2026-06.zim'
db_path = projects / 'data' / 'db' / 'wikipull.db'
supplement_path = projects / 'data' / 'zim_supplement'

neo4j_uri = 'bolt://localhost:7687'
wiki_api = 'https://en.wikipedia.org/w/api.php'

neo4j_user = 'neo4j'
neo4j_password = keyring.get_password('neo4j', neo4j_user)

session = requests.Session()
session.headers.update({
    'User-Agent': 'KG_plugger/1.0 (https://github.com/shalombear/kg)'
})

drops = '.hatnote, .sidebar, .navbox, .mw-references-wrap, .mw-cite-backlink, .mw-editsection, .navbox-styles'
drops += ', .reference, .cite-bracket, .Z3988, .refbegin, .toclimit-3, style, .mw-empty-elt, .reflist'
drops += ', .references, .mw-references, .external-links, .authority-control, .sistersitebox, .metadata'
drops += ', .ambox, .ombox, .vertical-navbox, .infobox'

CACHE_MISS = object()

def batch_paths(paths, size=50):
    for i in range(0, len(paths), size):
        yield paths[i:i + size]

def connect_graph():
    driver = GraphDatabase.driver(
        neo4j_uri,
        auth=(neo4j_user, neo4j_password)
    )
    driver.verify_connectivity()
    return driver

def get_missing_paths():
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            'SELECT DISTINCT target_path '
            'FROM crawl_errors '
            'WHERE error_type = ? '
            'ORDER BY target_path',
            ('missing_path',)
        ).fetchall()

    return [row[0] for row in rows]

def get_unavailable_paths():
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            'SELECT DISTINCT source_path '
            'FROM crawl_errors '
            'WHERE error_type = ? '
            'ORDER BY source_path',
            ('unavailable_article',)
        ).fetchall()

    return [row[0] for row in rows]

def resolve_paths(paths):
    response = session.post(
        wiki_api,
        data={
            'action': 'query',
            'titles': '|'.join(paths),
            'redirects': 1,
            'format': 'json',
            'formatversion': 2,
            'maxlag': 5
        },
        timeout=30
    )
    response.raise_for_status()
    result = response.json()
    if 'error' in result:
        raise RuntimeError(result['error'])

    return result

def parse_resolution(paths, result):
    query = result['query']
    normalized = {
        r['from']: r['to']
        for r in query.get('normalized', [])
    }
    redirects = {
        r['from']: r['to']
        for r in query.get('redirects', [])
    }
    existing = {p['title'] for p in query['pages'] if 'pageid' in p}

    resolved ={}
    unresolved = []

    for path in paths:
        title = normalized.get(path, path)
        title = redirects.get(title, title)

        if title in existing:
            resolved[path] = title.replace(' ', '_')
        else:
            unresolved.append(path)

    return resolved, unresolved

def get_article_html(path):
    response = session.get(
        wiki_api,
        params={
            'action': 'parse',
            'page': path,
            'prop': 'text',
            'format': 'json',
            'formatversion': 2,
            'maxlag': 5
        },
        timeout=30
    )

    response.raise_for_status()
    result = response.json()

    if 'error' in result:
        raise RuntimeError(result['error'])

    return result['parse']['text']

def get_incoming_paths(target_paths):
    placeholders = ','.join('?' for _ in target_paths)

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            'SELECT DISTINCT source_path '
            'FROM crawl_errors '
            'WHERE error_type = ? '
            f'AND target_path IN ({placeholders})',
            ('missing_path', *target_paths)
        ).fetchall()

    return [row[0] for row in rows]

def validate_paths(driver, paths):
    records, _, _ = driver.execute_query(
        """
        UNWIND $paths AS path
        MATCH (a:Article {path: path})
        RETURN a.path AS path
        """,
        paths=paths,
        database_='neo4j'
    )

    return {record['path'] for record in records}

def extract_paths(html):
    tree = LexborHTMLParser(html)
    content = tree.css_first('.mw-parser-output')

    if content is None:
        raise ValueError('Missing article container')

    for node in content.css(drops):
        node.decompose()

    paths = set()

    for link in content.css('a[href]'):
        href = link.attributes['href']

        if not href.startswith('/wiki'):
            continue

        path = unquote(href[6:].split('#', 1)[0])
        if path.startswith((
            'File:', 'Special:', 'Template:',
            'Template_talk:', 'Wikipedia:'
        )):
            continue
        if path:
            paths.add(path)

    return paths

def resolve_zim_path(path):
    try:
        return reader.resolve_path(path)
    except KeyError:
        return None

def normalize_link(href, source_path, source_segments=None):
    path = href.split('#', 1)[0]
    if not path or path.lower().startswith(('http:', 'https:', 'geo:', '//')):
        return None
    if '/' not in path and '/' not in source_path and path not in ('.', '..'):
        return unquote(path) or None

    if path.startswith('/'):
        segments = []
    elif source_segments is not None:
        segments = source_segments.copy()
    else:
        segments = source_path.split('/')[:-1]
    path = path.removeprefix('/')

    for segment in path.split('/'):
        if segment == '.':
            continue
        elif segment == '..':
            if segments:
                segments.pop()
            continue
        segments.append(segment)

    return unquote('/'.join(segments)) or None


class ZimReader:
    def __init__(self, archive_path):
        self.zim = Archive(archive_path)
        self.path_cache = {}

    def resolve_path(self, path, *, source_path=None, seen=None):
        if source_path is not None:
            path = normalize_link(path, source_path)
        if path is None:
            return None

        resolved_path = self.path_cache.get(path, CACHE_MISS)
        if resolved_path is not CACHE_MISS:
            if resolved_path is None:
                raise KeyError(path)
            return resolved_path

        try:
            entry = self.zim.get_entry_by_path(path)
        except KeyError:
            self.path_cache[path] = None
            raise

        return self._resolve_entry(entry, seen=seen)

    def _resolve_entry(self, entry, *, seen=None):
        if seen is None:
            seen = set()

        original_path = entry.path

        resolved_path = self.path_cache.get(original_path, CACHE_MISS)
        if resolved_path is not CACHE_MISS:
            if resolved_path is None:
                raise KeyError(original_path)
            return resolved_path

        if original_path in seen:
            raise KeyError(f'Redirect cycle at {original_path!r}')
        seen.add(original_path)

        if entry.is_redirect:
            target_entry = entry.get_redirect_entry()
            resolved_path = self._resolve_entry(target_entry, seen=seen)
            self.path_cache[original_path] = resolved_path
            return resolved_path

        item = entry.get_item()
        if item.size > 2048:
            self.path_cache[original_path] = original_path
            return original_path
        content = item.content
        has_mrm = re.search(rb'http-equiv\s*=', content[:512], re.IGNORECASE) is not None
        if has_mrm:
            document = LexborHTMLParser(bytes(content))
            refresh = document.css_first('meta[http-equiv="refresh" i]')

            if refresh is not None:
                refresh_content = refresh.attributes.get('content') or ''
                match = re.fullmatch(r"""[^;]*;\s*url\s*=\s*(?:(['"])(.*?)\1|(.*?))\s*""", refresh_content,
                                     re.IGNORECASE)
                if match is None:
                    raise KeyError(f'Could not extract meta-refresh URL from {original_path!r}')
                raw_target = match[2] if match[1] else match[3]
                if match[1] is None and raw_target.startswith("'"):
                    raw_refresh = re.search(
                        rb"""<meta\s+http-equiv="refresh"\s+content="[^"]*?;\s*url\s*=\s*'(.*?)'"\s*/?>""",
                        bytes(content),
                        re.IGNORECASE
                    )
                    if raw_refresh:
                        raw_target = raw_refresh[1].decode('utf-8')
                if match[1] is None and raw_target.startswith(("'./", '"./')) and '#' in raw_target:
                    raw_target = raw_target[1:]
                target = normalize_link(raw_target, original_path)
                if target is None:
                    print(f'Excluded meta refresh from {original_path!r}: {raw_target!r}', flush=True)
                    raise KeyError(raw_target)

                try:
                    resolved_path = self.resolve_path(target, seen=seen)
                except KeyError:
                    print(
                        f'Unresolved meta refresh from {original_path!r}: '
                        f'raw URL {raw_target!r}, normalized target {target!r}',
                        flush=True
                    )
                    raise
                self.path_cache[original_path] = resolved_path

                return resolved_path
        self.path_cache[original_path] = original_path
        return original_path

def apply_patch(tx, path, incoming_paths, outgoing_paths):
    tx.run(
        """
        MERGE (a:Article {path: $path})
        REMOVE a.zim_entry_id
        """,
        path=path
    ).consume()
    tx.run(
        """
        MATCH (target:Article {path: $path})
        UNWIND $incoming_paths AS source_path
        MATCH (source:Article {path: source_path})
        MERGE (source)-[:LINKS_TO]->(target)
        """,
        path=path,
        incoming_paths=incoming_paths
    ).consume()
    tx.run(
        """
        MATCH (source:Article {path: $path})
        UNWIND $outgoing_paths AS target_path
        MATCH (target:Article {path: target_path})
        MERGE (source)-[:LINKS_TO]->(target)
        """,
        path=path,
        outgoing_paths=outgoing_paths
    ).consume()

def patch_article(driver, path, incoming_paths, outgoing_paths):
    incoming_paths = sorted(set(incoming_paths) - set(path))
    outgoing_paths = sorted(set(outgoing_paths) - set(path))

    with driver.session(database='neo4j') as session:
        session.execute_write(
            apply_patch, path, incoming_paths, outgoing_paths
        )


reader = ZimReader(str(zim_path))

if __name__ == '__main__':
    paths = get_missing_paths()
    # result = resolve_paths(paths)
    # with open('resolution_cache.json', 'w', encoding='utf-8') as f:
    #     json.dump(result, f, ensure_ascii=False)

    # html = get_article_html('Turkey')
    # with open('turkey_cache.json', 'w', encoding='utf-8') as f:
    #     json.dump(html, f, ensure_ascii=False)

    with open('turkey_cache.json', 'r', encoding='utf-8') as f:
        html = json.load(f)

    with open('resolution_cache.json', encoding='utf-8') as f:
        result = json.load(f)

    # unavailable_results = []
    # for batch in batches:
    #     unavailable_results.append(resolve_paths(batch))
    #     sleep(0.5)
    #
    # with open('unavailable_cache.json', 'w', encoding='utf-8') as f:
    #     json.dump(unavailable_results, f, ensure_ascii=False)

    resolved, unresolved = parse_resolution(paths, result)

    turkey_paths = [
        source for source, target in resolved.items()
        if target == 'Turkey'
    ]

    incoming_paths = get_incoming_paths(turkey_paths)
    outgoing_paths = extract_paths(html)

    with connect_graph() as driver:
        valid_incoming = validate_paths(driver, incoming_paths)
        valid_outgoing = validate_paths(driver, list(outgoing_paths))

    unmatched_outgoing = outgoing_paths - valid_outgoing

    zim_resolved = {
        path: resolve_zim_path(path)
        for path in unmatched_outgoing
    }

    resolved_targets = {
        target for target in zim_resolved.values()
        if target is not None
    }

    with connect_graph() as driver:
        valid_resolved = validate_paths(driver, list(resolved_targets))

    print('Unresolved ZIM paths:', sum(
        target is None for target in zim_resolved.values()
    ))

    print('Unmatched targets:', len(
        resolved_targets - valid_resolved
    ))

    final_outgoing = valid_outgoing | valid_resolved
    final_outgoing.discard('Turkey')

    print('Final outgoing:', len(final_outgoing))

    # with connect_graph() as driver:
    #     patch_article(
    #         driver,
    #         'Turkey',
    #         valid_incoming,
    #         final_outgoing
    #     )
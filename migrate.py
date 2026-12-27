import csv
import sqlite3
import subprocess
from pathlib import Path
from time import perf_counter

projects = Path(__file__).resolve().parent.parent

db_path = projects / 'data' / 'db' / 'wikipull.db'
export_dir = projects / 'data' / 'graph' / 'export'
neo4j_admin = Path(r'C:\neo4j\bin\neo4j-admin.bat')

def export_nodes(conn):
    with (export_dir / 'articles.csv').open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow([
            ':ID(Article)',
            'path:string',
            'zim_entry_id:long'
        ])
        writer.writerows(conn.execute(
            'SELECT id, path, zim_entry_id FROM articles'
        ))

def export_edges(conn):
    with (export_dir / 'edges.csv').open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow([
            ':START_ID(Article)',
            ':END_ID(Article)'
        ])
        writer.writerows(conn.execute(
            'SELECT parent_id, child_id FROM edges'
        ))

def export_graph():
    export_dir.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(
        db_path.as_uri() + '?mode=ro', uri=True
    ) as conn:
        export_nodes(conn)
        export_edges(conn)

def import_graph():
    subprocess.run([
        str(neo4j_admin),
        'database', 'import', 'full', 'neo4j',
        '--id-type=integer',
        '--strict=true',
        '--bad-tolerance=0',
        '--skip-bad-relationships=false',
        '--skip-duplicate-nodes=false',
        '--max-off-heap-memory=16g',
        '--input-encoding=utf-8',
        '--trim-strings=false',
        '--legacy-style-quoting=false',
        f'--report-file={export_dir / "import_report.log"}',
        '--verbose',
        f'--nodes=Article={export_dir / "articles.csv"}',
        f'--relationships=LINKS_TO={export_dir / "edges.csv"}'
    ], check=True)

def main():
    start = perf_counter()

    export_graph()
    exported = perf_counter()
    print(f'Export: {exported - start:.2f} seconds')

    import_graph()
    finished = perf_counter()
    print(f'Import: {finished - exported:.2f} seconds')
    print(f'Total: {finished - start:.2f} seconds')


if __name__ == '__main__':
    main()
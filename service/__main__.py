import argparse
import os

from .api import make_server
from .logging_config import configure_logging
from .markdown import GITHUB_MARKDOWN_URL


def main():
    parser = argparse.ArgumentParser(description="Document Processing Pipeline API")
    parser.add_argument("--db", default="jobs.sqlite3")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"),
                        help="PostgreSQL URL. Also read from DATABASE_URL.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--markdown-url", nargs="?", const=GITHUB_MARKDOWN_URL,
                        help="Enable Markdown rendering with GitHub or the supplied HTTP(S) URL")
    args = parser.parse_args()
    configure_logging()
    with make_server(args.database_url or args.db, args.port, host=args.host,
                     markdown_url=args.markdown_url) as server:
        print(f"API listening at http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

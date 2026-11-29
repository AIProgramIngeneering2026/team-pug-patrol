import argparse

from .api import make_server


def main():
    parser = argparse.ArgumentParser(description="Document Processing Pipeline API")
    parser.add_argument("--db", default="jobs.sqlite3")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with make_server(args.db, args.port) as server:
        print(f"API listening at http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

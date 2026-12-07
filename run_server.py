import sys

from mural.server import serve

if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "mural.db"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8080
    print(f"mural backend on 127.0.0.1:{port}, db={db}", flush=True)
    serve(db, "127.0.0.1", port).serve_forever()

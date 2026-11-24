import os

from waitress import serve

from server.app import create_app

if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8080"))
    app = create_app()
    print(f"Энергоконтроль · http://{host}:{port}", flush=True)
    serve(app, host=host, port=port)

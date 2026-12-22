import argparse
import json
import traceback
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from uuid import uuid4

from .corpus import DATA
from .evaluate import evaluate
from .lm_studio import LMStudio, ModelError
from .project import Project, read_json
from .search import METHODS


UI_PAGE = Path(__file__).with_name("ui.html")


class Busy(RuntimeError):
    pass


class Jobs:
    def __init__(self):
        self.lock = Lock()
        self.history = OrderedDict()
        self.running = None
        self.worker = None

    def start(self, action, callback):
        with self.lock:
            if self.running is not None:
                raise Busy(f"Уже выполняется задача {self.running}")
            identifier = uuid4().hex
            self.running = identifier
            self.history[identifier] = {
                "id": identifier, "action": action, "status": "running",
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            if len(self.history) > 30:
                self.history.popitem(last=False)

        def progress(detail):
            with self.lock:
                self.history[identifier]["progress"] = detail

        def run():
            try:
                result = {"status": "completed", "result": callback(progress)}
            except (ValueError, ModelError, OSError) as error:
                result = {"status": "failed", "error": str(error)}
            except Exception:
                traceback.print_exc()
                result = {"status": "failed", "error": "Внутренняя ошибка. Подробности в терминале сервиса."}
            finally:
                with self.lock:
                    self.history[identifier].update(result, finished_at=datetime.now(timezone.utc).isoformat())
                    self.running = None

        self.worker = Thread(target=run, daemon=False)
        self.worker.start()
        return identifier

    def get(self, identifier):
        with self.lock:
            item = self.history.get(identifier)
            return dict(item) if item else None


def boolean(payload, name, default=False):
    value = payload.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} должно быть true или false.")
    return value


def question_params(payload):
    question = payload.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > 1600:
        raise ValueError("Поле question должно содержать от 1 до 1600 символов.")
    method = payload.get("method", "hybrid")
    if method not in METHODS:
        raise ValueError("Допустимые методы: bm25, dense, hybrid.")
    limit = payload.get("limit", 5)
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Поле limit должно быть целым числом от 1 до 10.")
    return question.strip(), method, limit


def handler_for(project, jobs):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, value):
            data = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self.send_body(status, data, "application/json; charset=utf-8")

        def send_body(self, status, data, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                             "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def local_request(self):
            port = self.server.server_port
            host = self.headers.get("Host", "").lower()
            if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
                self.reply(403, {"error": "Используйте локальный адрес 127.0.0.1."})
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin != f"http://{host}":
                self.reply(403, {"error": "Откройте интерфейс по тому же локальному адресу, что и API."})
                return False
            return True

        def do_GET(self):
            if not self.local_request():
                return
            try:
                if self.path == "/":
                    self.send_body(200, UI_PAGE.read_bytes(), "text/html; charset=utf-8")
                elif self.path == "/status":
                    self.reply(200, project.state())
                elif self.path == "/corpus/manifest":
                    self.reply(200, project.manifest())
                elif self.path == "/evaluation":
                    result = read_json(DATA / "evaluation.json")
                    self.reply(200, result) if result else self.reply(404, {"error": "Эксперимент ещё не выполнен."})
                elif self.path.startswith("/jobs/"):
                    item = jobs.get(self.path.removeprefix("/jobs/"))
                    self.reply(200, item) if item else self.reply(404, {"error": "Задача не найдена."})
                else:
                    self.reply(404, {"error": "Маршрут не найден."})
            except ValueError as error:
                self.reply(409, {"error": str(error)})
            except OSError:
                self.reply(500, {"error": "Не удалось прочитать данные приложения."})

        def do_POST(self):
            if not self.local_request():
                return
            if self.headers.get_content_type() != "application/json":
                self.reply(415, {"error": "Укажите Content-Type: application/json."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    self.reply(413, {"error": "Тело запроса должно содержать от 1 до 8192 байт."})
                    return
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict):
                    raise ValueError("Тело должно быть объектом JSON.")
                self.post(payload)
            except (ValueError, UnicodeError) as error:
                self.reply(400, {"error": str(error)})
            except Busy as error:
                self.reply(409, {"error": str(error)})
            except ModelError as error:
                self.reply(503, {"error": str(error)})

        def post(self, payload):
            if self.path == "/search":
                self.reply(200, project.search(*question_params(payload)))
                return
            if self.path == "/ask":
                self.reply(200, project.ask(*question_params(payload)))
                return
            if self.path == "/corpus/download":
                cached = boolean(payload, "cached")
                task = lambda notify: project.download(cached, notify)
            elif self.path == "/index/build":
                allow = boolean(payload, "allow_incomplete")
                task = lambda notify: project.build(allow, notify)
            elif self.path == "/index/update":
                allow = boolean(payload, "allow_incomplete")
                task = lambda notify: project.update(allow, notify)
            elif self.path == "/evaluate":
                task = lambda notify: evaluate(project, notify)
            else:
                self.reply(404, {"error": "Маршрут не найден."})
                return
            identifier = jobs.start(self.path, task)
            self.reply(202, {"job": identifier, "status_url": f"/jobs/{identifier}"})

    return Handler


def port(value):
    result = int(value)
    if not 1024 <= result <= 65535:
        raise argparse.ArgumentTypeError("Порт должен быть в диапазоне 1024–65535.")
    return result


def main():
    parser = argparse.ArgumentParser(description="Локальный REST API RAG для материалов РГУ им. А. Н. Косыгина")
    actions = parser.add_subparsers(dest="action", required=True)
    serve = actions.add_parser("serve", help="Запустить REST API на 127.0.0.1")
    serve.add_argument("--port", type=port, default=8765)
    serve.add_argument("--lm-port", type=port, default=1234)
    serve.add_argument("--lm-url", help="Базовый адрес API LLM Провайдера", default="http://100.70.129.119:1234/v1")
    serve.add_argument("--embedding-model", default="text-embedding-qwen3-embedding-4b")
    serve.add_argument("--chat-model", default="qwen/qwen3.5-9b")
    args = parser.parse_args()
    try:
        models = LMStudio(args.lm_port, args.embedding_model, args.chat_model, base_url=args.lm_url)
    except ValueError as error:
        parser.error(str(error))
    jobs = Jobs()
    try:
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(Project(models), jobs)) as server:
            print(f"Интерфейс и REST API: http://127.0.0.1:{args.port}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        print("Сервис остановлен. Уже запущенная задача завершит запись текущего результата.")
    finally:
        if jobs.worker is not None:
            jobs.worker.join()
        models.client.close()


if __name__ == "__main__":
    main()

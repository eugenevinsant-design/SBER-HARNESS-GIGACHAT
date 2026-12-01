import os
import sys
import threading
import time
import http.server
import webview

# cmd.exe по умолчанию в CP866 — русские print'ы дают кракозябры.
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# Определяем базовую директорию
if getattr(sys, 'frozen', False):
    BASE_DIR = sys._MEIPASS
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

HTML_PATH = os.path.join(BASE_DIR, 'extension', 'popup.html')
BRIDGE_DIR = os.path.join(BASE_DIR, 'bridge')

# Папка проекта по умолчанию (можно менять через переменную окружения)
PROJECT_DIR = os.environ.get(
    "REPO_PROJECT_DIR",
    os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else BASE_DIR,
)

# Добавляем папку с мостом в путь, чтобы импортировать bridge.py
sys.path.insert(0, BRIDGE_DIR)

import bridge

# Переопределяем переменные моста под наше приложение
bridge.base_dir = os.path.abspath(PROJECT_DIR)
bridge.PORT = int(os.environ.get("REPDESK_PORT", "8765"))
bridge.TOK = os.environ.get("REPDESK_TOK", "rdsk-2026-11")

def start_server():
    """Запуск HTTP-сервера моста в фоновом потоке"""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", bridge.PORT), bridge.Handler)
    print(f"Мост запущен на 127.0.0.1:{bridge.PORT}, BASE={bridge.base_dir}")
    server.serve_forever()

class Api:
    def get_config(self):
        return {'tok': bridge.TOK, 'port': bridge.PORT, 'bridge': f'http://127.0.0.1:{bridge.PORT}'}

    def select_folder(self):
        # Нативный диалог pywebview. create_file_dialog должен выполняться
        # в UI-потоке — pywebview сам маршалит вызов, если окно существует.
        try:
            import webview as _wv
            win = _wv.windows[0] if _wv.windows else None
            if not win:
                return None
            result = win.create_file_dialog(_wv.FOLDER_DIALOG, allow_multiple=False)
            if not result:
                return None
            return result[0] if isinstance(result, (list, tuple)) else result
        except Exception as e:
            print('select_folder error:', e)
            return None

if __name__ == '__main__':
    # 1. Запускаем мост в фоне
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    
    # Даем время мосту запуститься
    time.sleep(1)

    # 2. Создаем окно
    api = Api()
    window = webview.create_window(
        title='RepoDesk AI',
        url=HTML_PATH,
        width=1400,
        height=900,
        min_size=(1000, 600),
        background_color='#1e1e1e',
        text_select=True,
        js_api=api
    )

    webview.start(debug=True, http_server=True)

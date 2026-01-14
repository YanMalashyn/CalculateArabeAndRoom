#!/usr/bin/env python3
"""
TorrServer Proxy с буферизацией для стабильного стриминга на VLC Android TV.

Решает проблемы:
- Прерывание воспроизведения из-за недостаточной буферизации
- Таймауты VLC при медленной раздаче торрента
- Обрывы соединения при нестабильной сети

Использование:
    python proxy.py [--port 8090] [--torrserver http://192.168.1.100:8090]

Затем в VLC открывайте:
    http://<IP_прокси>:8090/stream/<hash>/<file_index>
"""

import argparse
import http.server
import io
import logging
import socket
import socketserver
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from typing import Optional

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
logger = logging.getLogger(__name__)


class BufferConfig:
    """Конфигурация буферизации"""
    # Размер предварительного буфера (5 MB)
    PREBUFFER_SIZE = 5 * 1024 * 1024
    # Размер чанка для чтения (256 KB)
    CHUNK_SIZE = 256 * 1024
    # Таймаут ожидания данных от TorrServer (секунды)
    READ_TIMEOUT = 60
    # Таймаут соединения (секунды)
    CONNECT_TIMEOUT = 30
    # Максимум повторных попыток при ошибке
    MAX_RETRIES = 5
    # Задержка между попытками (секунды)
    RETRY_DELAY = 2
    # Размер кэша стримов
    STREAM_CACHE_SIZE = 10


class StreamBuffer:
    """Буфер для одного потока с предзагрузкой"""

    def __init__(self, url: str, start_byte: int = 0):
        self.url = url
        self.start_byte = start_byte
        self.buffer = io.BytesIO()
        self.buffer_lock = threading.Lock()
        self.bytes_loaded = 0
        self.total_size: Optional[int] = None
        self.content_type = "video/mp4"
        self.is_loading = False
        self.load_error: Optional[str] = None
        self.stop_event = threading.Event()

    def start_loading(self):
        """Запуск фоновой загрузки"""
        if self.is_loading:
            return
        self.is_loading = True
        thread = threading.Thread(target=self._load_data, daemon=True)
        thread.start()

    def stop_loading(self):
        """Остановка загрузки"""
        self.stop_event.set()

    def _load_data(self):
        """Фоновая загрузка данных с TorrServer"""
        retries = 0

        while not self.stop_event.is_set() and retries < BufferConfig.MAX_RETRIES:
            try:
                headers = {}
                if self.start_byte > 0:
                    headers['Range'] = f'bytes={self.start_byte + self.bytes_loaded}-'

                req = urllib.request.Request(self.url, headers=headers)

                with urllib.request.urlopen(
                    req,
                    timeout=BufferConfig.CONNECT_TIMEOUT
                ) as response:
                    # Получаем информацию о контенте
                    if self.total_size is None:
                        content_range = response.headers.get('Content-Range')
                        if content_range and '/' in content_range:
                            self.total_size = int(content_range.split('/')[-1])
                        else:
                            content_length = response.headers.get('Content-Length')
                            if content_length:
                                self.total_size = int(content_length) + self.start_byte

                    content_type = response.headers.get('Content-Type')
                    if content_type:
                        self.content_type = content_type

                    # Читаем данные чанками
                    while not self.stop_event.is_set():
                        chunk = response.read(BufferConfig.CHUNK_SIZE)
                        if not chunk:
                            break

                        with self.buffer_lock:
                            self.buffer.seek(0, 2)  # В конец
                            self.buffer.write(chunk)
                            self.bytes_loaded += len(chunk)

                        retries = 0  # Сбрасываем счётчик при успехе

                    logger.info(f"Загрузка завершена: {self.bytes_loaded} байт")
                    break

            except (urllib.error.URLError, socket.timeout) as e:
                retries += 1
                self.load_error = str(e)
                logger.warning(f"Ошибка загрузки (попытка {retries}): {e}")

                if retries < BufferConfig.MAX_RETRIES:
                    time.sleep(BufferConfig.RETRY_DELAY * retries)

            except Exception as e:
                self.load_error = str(e)
                logger.error(f"Критическая ошибка загрузки: {e}")
                break

        self.is_loading = False

    def read(self, size: int, offset: int) -> Optional[bytes]:
        """Чтение данных из буфера"""
        local_offset = offset - self.start_byte

        # Ждём пока данные загрузятся
        wait_start = time.time()
        while local_offset + size > self.bytes_loaded:
            if not self.is_loading:
                if self.load_error:
                    return None
                # Если загрузка завершена, отдаём что есть
                if self.bytes_loaded > local_offset:
                    size = self.bytes_loaded - local_offset
                    break
                return None

            if time.time() - wait_start > BufferConfig.READ_TIMEOUT:
                logger.warning("Таймаут ожидания данных")
                return None

            time.sleep(0.1)

        with self.buffer_lock:
            self.buffer.seek(local_offset)
            return self.buffer.read(size)

    def get_prebuffer_progress(self) -> float:
        """Прогресс предзагрузки (0.0 - 1.0)"""
        return min(1.0, self.bytes_loaded / BufferConfig.PREBUFFER_SIZE)

    def wait_for_prebuffer(self, timeout: float = 30) -> bool:
        """Ожидание заполнения предварительного буфера"""
        start = time.time()
        while self.bytes_loaded < BufferConfig.PREBUFFER_SIZE:
            if not self.is_loading:
                return self.bytes_loaded > 0
            if time.time() - start > timeout:
                return self.bytes_loaded > 0
            progress = self.get_prebuffer_progress() * 100
            logger.info(f"Буферизация: {progress:.1f}% ({self.bytes_loaded // 1024} KB)")
            time.sleep(0.5)
        return True


class StreamCache:
    """Кэш активных стримов"""

    def __init__(self, max_size: int = BufferConfig.STREAM_CACHE_SIZE):
        self.max_size = max_size
        self.cache: OrderedDict[str, StreamBuffer] = OrderedDict()
        self.lock = threading.Lock()

    def get_or_create(self, url: str, start_byte: int = 0) -> StreamBuffer:
        """Получить существующий буфер или создать новый"""
        cache_key = f"{url}:{start_byte}"

        with self.lock:
            if cache_key in self.cache:
                self.cache.move_to_end(cache_key)
                return self.cache[cache_key]

            # Удаляем старые буферы если кэш полон
            while len(self.cache) >= self.max_size:
                old_key, old_buffer = self.cache.popitem(last=False)
                old_buffer.stop_loading()
                logger.info(f"Удалён старый буфер: {old_key[:50]}...")

            # Создаём новый буфер
            buffer = StreamBuffer(url, start_byte)
            self.cache[cache_key] = buffer
            return buffer

    def clear(self):
        """Очистка всех буферов"""
        with self.lock:
            for buffer in self.cache.values():
                buffer.stop_loading()
            self.cache.clear()


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    """HTTP обработчик для прокси"""

    torrserver_url: str = "http://127.0.0.1:8090"
    stream_cache: StreamCache = StreamCache()

    def log_message(self, format, *args):
        logger.info(f"{self.address_string()} - {format % args}")

    def do_GET(self):
        """Обработка GET запроса"""
        path = self.path

        # Проверяем путь
        if path.startswith('/stream/'):
            self._handle_stream()
        elif path == '/status':
            self._handle_status()
        elif path.startswith('/echo/'):
            # Прямой проброс на TorrServer
            self._handle_proxy()
        else:
            self._handle_proxy()

    def _handle_stream(self):
        """Обработка стриминга с буферизацией"""
        # Формируем URL к TorrServer
        torrserver_path = self.path
        full_url = f"{self.torrserver_url}{torrserver_path}"

        # Получаем Range если есть
        range_header = self.headers.get('Range')
        start_byte = 0
        if range_header and range_header.startswith('bytes='):
            range_spec = range_header[6:]
            if '-' in range_spec:
                start_str = range_spec.split('-')[0]
                if start_str:
                    start_byte = int(start_str)

        logger.info(f"Запрос стрима: {torrserver_path[:50]}... (offset: {start_byte})")

        # Получаем или создаём буфер
        buffer = self.stream_cache.get_or_create(full_url, start_byte)
        buffer.start_loading()

        # Ждём предварительную буферизацию
        if start_byte == 0:
            logger.info("Ожидание предварительной буферизации...")
            if not buffer.wait_for_prebuffer():
                self.send_error(503, "Не удалось буферизировать данные")
                return

        # Отправляем заголовки
        if start_byte > 0 and buffer.total_size:
            self.send_response(206)
            self.send_header('Content-Range',
                           f'bytes {start_byte}-{buffer.total_size-1}/{buffer.total_size}')
        else:
            self.send_response(200)

        self.send_header('Content-Type', buffer.content_type)
        if buffer.total_size:
            content_length = buffer.total_size - start_byte
            self.send_header('Content-Length', str(content_length))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        # Стримим данные клиенту
        offset = start_byte
        chunk_size = BufferConfig.CHUNK_SIZE

        try:
            while True:
                data = buffer.read(chunk_size, offset)
                if data is None:
                    break
                if not data:
                    # Конец данных
                    break

                self.wfile.write(data)
                offset += len(data)

        except (BrokenPipeError, ConnectionResetError):
            logger.info("Клиент отключился")
        except Exception as e:
            logger.error(f"Ошибка при стриминге: {e}")

    def _handle_proxy(self):
        """Прямой проброс запроса на TorrServer"""
        full_url = f"{self.torrserver_url}{self.path}"

        try:
            # Копируем заголовки
            headers = {}
            for key in ['Range', 'Accept', 'User-Agent']:
                if key in self.headers:
                    headers[key] = self.headers[key]

            req = urllib.request.Request(full_url, headers=headers)

            with urllib.request.urlopen(req, timeout=BufferConfig.CONNECT_TIMEOUT) as response:
                # Отправляем статус
                self.send_response(response.status)

                # Копируем заголовки ответа
                for key, value in response.headers.items():
                    if key.lower() not in ['transfer-encoding', 'connection']:
                        self.send_header(key, value)
                self.end_headers()

                # Передаём данные
                while True:
                    chunk = response.read(BufferConfig.CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)

        except urllib.error.HTTPError as e:
            self.send_error(e.code, str(e.reason))
        except Exception as e:
            logger.error(f"Ошибка проброса: {e}")
            self.send_error(502, str(e))

    def _handle_status(self):
        """Статус прокси сервера"""
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()

        cache_info = []
        for key, buf in self.stream_cache.cache.items():
            cache_info.append({
                'url': key[:100],
                'loaded': buf.bytes_loaded,
                'total': buf.total_size,
                'loading': buf.is_loading
            })

        import json
        status = {
            'status': 'running',
            'torrserver': self.torrserver_url,
            'active_streams': len(self.stream_cache.cache),
            'streams': cache_info
        }
        self.wfile.write(json.dumps(status, indent=2).encode())


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Многопоточный HTTP сервер"""
    allow_reuse_address = True
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(
        description='TorrServer Proxy с буферизацией для VLC Android TV'
    )
    parser.add_argument(
        '--port', '-p',
        type=int,
        default=8091,
        help='Порт прокси сервера (по умолчанию: 8091)'
    )
    parser.add_argument(
        '--torrserver', '-t',
        type=str,
        default='http://127.0.0.1:8090',
        help='URL TorrServer (по умолчанию: http://127.0.0.1:8090)'
    )
    parser.add_argument(
        '--prebuffer', '-b',
        type=int,
        default=5,
        help='Размер предварительного буфера в MB (по умолчанию: 5)'
    )

    args = parser.parse_args()

    # Применяем настройки
    BufferConfig.PREBUFFER_SIZE = args.prebuffer * 1024 * 1024
    ProxyHandler.torrserver_url = args.torrserver.rstrip('/')

    # Запускаем сервер
    server_address = ('0.0.0.0', args.port)
    httpd = ThreadedHTTPServer(server_address, ProxyHandler)

    local_ip = socket.gethostbyname(socket.gethostname())

    print(f"""
╔══════════════════════════════════════════════════════════════╗
║         TorrServer Proxy для VLC Android TV                  ║
╠══════════════════════════════════════════════════════════════╣
║  Прокси запущен:      http://{local_ip}:{args.port:<5}                  ║
║  TorrServer:          {args.torrserver:<35} ║
║  Размер буфера:       {args.prebuffer} MB                                   ║
╠══════════════════════════════════════════════════════════════╣
║  Использование в VLC на Android TV:                          ║
║                                                              ║
║  1. Откройте nUM/Lampa как обычно                            ║
║  2. В настройках плеера выберите "Внешний"                   ║
║  3. Замените порт 8090 на {args.port:<4} в URL                       ║
║                                                              ║
║  Или откройте напрямую в VLC:                                ║
║  http://{local_ip}:{args.port}/stream/HASH/INDEX              ║
╠══════════════════════════════════════════════════════════════╣
║  Статус: http://{local_ip}:{args.port}/status                         ║
║  Нажмите Ctrl+C для остановки                                ║
╚══════════════════════════════════════════════════════════════╝
""")

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка сервера...")
        ProxyHandler.stream_cache.clear()
        httpd.shutdown()


if __name__ == '__main__':
    main()

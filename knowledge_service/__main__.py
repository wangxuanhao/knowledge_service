"""通过 python -m knowledge_service 运行；单个进程负责写入编排。"""
import argparse
import logging
import os
import sys


def main():
    from .core.config import load_environment
    load_environment()
    if os.name == 'nt' and not os.environ.get('PYTHONIOENCODING'):
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='Knowledge Service — 双时态、本体与过滤检索')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8100)
    parser.add_argument('--dsn', help='PostgreSQL 连接串；缺省时从 .env 的 KG_DATABASE_URL 或 POSTGRES_APP_* 解析')
    parser.add_argument('--demo', action='store_true', help='使用确定性的非语义哈希代替模型')
    args = parser.parse_args()
    if args.demo:
        os.environ['KG_EMBEDDING_BACKEND'] = 'demo'
    from .api import create_app
    from .core.logging import configure_logging
    import uvicorn

    app = create_app(args.dsn)
    app_logger = configure_logging()
    server_logger = logging.getLogger('uvicorn')
    server_logger.handlers = list(app_logger.handlers)
    server_logger.propagate = False
    server_logger.setLevel(logging.WARNING)
    app_logger.info('启动 Web 服务 · 监听地址=%s 端口=%d', args.host, args.port)
    uvicorn.run(app, host=args.host, port=args.port, access_log=False, log_config=None)


if __name__ == '__main__':
    main()

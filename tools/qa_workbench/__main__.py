import argparse
from os import getenv

import uvicorn

from .server import create_app


def main():
    parser = argparse.ArgumentParser(description='运行本机 QA 0.8.0 调试台。')
    parser.add_argument('--port', type=int, default=18120)
    parser.add_argument('--upstream', help='联调目标的 HTTPS 源地址。默认启动合成模式。')
    parser.add_argument('--ca-file', help='联调目标使用的内网 CA PEM 文件。')
    args = parser.parse_args()
    try:
        app = create_app(args.upstream, getenv('QA_SERVICE_TOKEN'), args.ca_file,
                         library_url=getenv('QA_WORKBENCH_LIBRARY_URL'),
                         upload_dir=getenv('QA_WORKBENCH_UPLOAD_DIR'),
                         docreader_address=getenv('QA_WORKBENCH_DOCREADER_ADDRESS'))
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(app, host='127.0.0.1', port=args.port, access_log=False, proxy_headers=False)


if __name__ == '__main__':
    main()

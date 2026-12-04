"""阅览员命令行入口：python3 -m woodcut <运行记录.json> [...]

完全离线：只读记录文件，不访问审核服务与电话钟。
"""

import sys

from .verifier import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

"""回归测试包：把仓库根目录加进 sys.path，便于直接 import 各模块。"""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
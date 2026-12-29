# SHP 建筑轮廓 -> 3D Tiles 白模的 Web 界面（纯 Python 引擎）。
# 容器里没有 Windows 的 _3dtile.exe，所以镜像只做 SHP；OSGB / GLB 请用 Windows 便携包。
# 依赖全走 apk 二进制包：Alpine 上 pip 现编 rasterio 要拉 gdal-dev/gcc，又慢又容易挂
# （上游 PyPI 也没发 musllinux wheel）。rasterio 会顺带装进 gdal、proj、matplotlib、
# boto3 一大串（后两个我们不调用，纯粹是它的依赖声明），约 61 MiB 下载 / 250 MiB 装完。
FROM alpine:3.22

# python3 自带 ensurepip 的 pip wheel，建 venv 不用再装 py3-pip；
# --system-site-packages 让 venv 复用 apk 装的 numpy / rasterio，只补一个纯 Python 的 pyshp。
RUN apk add --no-cache python3 py3-numpy py3-rasterio osmium-tool \
    && python3 -m venv --system-site-packages /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir pyshp

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONIOENCODING=utf-8 \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8000

WORKDIR /app
COPY build_3dtiles.py shp_tiles.py geoid_offset.py task_spec.py tree_styles.py pbf_clip.py osmium_tools.py web_gui.py process_tree.py scene_run.py ./
COPY data/egm2008_25_regional.tif ./data/

# 构建期就把依赖和命令行跑通，别等容器起不来才发现少个包
RUN python3 -c "import numpy, rasterio, shapefile, build_3dtiles, shp_tiles, task_spec, web_gui" \
    && python3 build_3dtiles.py --help >/dev/null \
    && python3 geoid_offset.py --help >/dev/null

EXPOSE 8000
# 输入 SHP 和输出瓦片都走这里，镜像里不留数据
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python3 -c "import urllib.request as u;u.urlopen('http://127.0.0.1:${WEB_PORT:-8000}/api/info', timeout=3)"

# 监听地址与端口由上面的环境变量决定，compose 里用 environment 覆盖即可
CMD ["python3", "-u", "/app/web_gui.py"]

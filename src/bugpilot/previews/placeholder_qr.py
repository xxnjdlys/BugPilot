"""占位出码子进程：不联网、不加载 miniprogram-ci，写出一张扫不出任何小程序的占位二维码。

`wechat.py` 在占位模式下以 `python -I -c <本文件内容> <输出路径>` 运行它，这是占位与
真实出码之间唯一的分叉点。内容只是一段说明文字，微信扫一扫只会显示文本；之后的校验、
重编码、原子替换与数据库更新由共用的父进程流水线完成。"""

import sys

import qrcode

TEXT = "BugPilot 占位二维码：未上传微信，不可扫码"

qrcode.make(TEXT, border=3, box_size=8).save(sys.argv[1], format="PNG")

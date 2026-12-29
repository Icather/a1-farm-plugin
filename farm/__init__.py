"""Private local desktop extension. No client or device is opened on import."""

VERSION = "1.0.0"


def open_plugin(context):
    if context.api != 1:
        raise ValueError("需要桌面插件接口 v1")
    from .window import open_window

    return open_window(context)

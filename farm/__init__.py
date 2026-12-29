"""Local desktop extension. No client or device is opened on import."""

VERSION = "2.0.0"
QUEUE = "a1_print_queue"
ORDERS = "a1_print_orders"


def open_plugin(context):
    if context.api != 2 or context.key not in (QUEUE, ORDERS):
        raise ValueError("请使用支持工作区插件的桌面版")
    from .session import open_page

    if context.key == QUEUE:
        from .window import Window

        return open_page(context, Window)
    from .orders_ui import OrderPanel

    return open_page(context, OrderPanel)

"""Local desktop extension. No client or device is opened on import."""

VERSION = "2.6.1"
QUEUE = "a1_print_queue"
ORDERS = "a1_print_orders"


def _ai_interface(plugin_id):
    if plugin_id == QUEUE:
        from . import ai_queue as interface
    elif plugin_id == ORDERS:
        from . import ai_orders as interface
    else:
        raise ValueError("未知农场插件")
    return interface


def ai_tools(plugin_id):
    return _ai_interface(plugin_id).tools.describe()


def ai_call(page, name, args):
    context = getattr(page, "context", None)
    plugin_id = getattr(context, "key", None)
    return _ai_interface(plugin_id).tools.call(page, name, args)


def open_plugin(context):
    if context.api != 2 or context.key not in (QUEUE, ORDERS):
        raise ValueError("请使用支持工作区插件的桌面版")
    from .session import open_page

    if context.key == QUEUE:
        from .window import Window

        return open_page(context, Window)
    from .orders_ui import OrderPanel

    return open_page(context, OrderPanel)

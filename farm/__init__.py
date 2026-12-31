"""A1 project board. The plugin records intentions and evidence only."""

VERSION = "3.0.2"
BOARD = "a1_print_board"

# Compatibility names for historical source tests. No legacy code ships in this package.
QUEUE, ORDERS = "a1_print_queue", "a1_print_orders"


def ai_tools(plugin_id):
    if plugin_id != BOARD:
        return []
    from .board_api import SPECS
    return list(SPECS.values())


def ai_call(page, name, args):
    from .board_api import execute
    return execute(page, name, args)


def open_plugin(context):
    if context.api != 2 or context.key != BOARD:
        raise ValueError("请在支持工作区插件的套件中使用打印看板")
    from .board_ui import Board
    return Board(context)

# coding=utf-8
"""Test-support plugin: offers ``print_recovery_pending``, true while a flag file exists."""

import os

__plugin_name__ = "Fake Print Recovery (test support)"
__plugin_pythoncompat__ = ">=3.7,<4"

__plugin_helpers__ = {"print_recovery_pending": lambda: os.path.exists(os.environ["FAKE_RECOVERY_FLAG"])}

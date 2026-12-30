from django.dispatch import Signal

user_is_active_changed = Signal()
user_is_active_changed.__doc__ = """
Providing arguments: ['sender', 'instance', 'is_active']
"""

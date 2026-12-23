from django.dispatch import Signal

organization_changed = Signal()
organization_changed.__doc__ = """
Providing arguments: ['instance', 'old_organization_id', 'organization_id']
"""

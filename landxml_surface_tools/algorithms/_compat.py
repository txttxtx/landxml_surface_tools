"""Helpers that keep the algorithms working on both Qt5 and Qt6 builds of QGIS."""


def qt_enum(cls, group, member):
    """Return cls.group.member, falling back to cls.member when there is no group.

    Qt6 (PyQt6) only exposes scoped enums, e.g. QIODevice.OpenModeFlag.ReadOnly;
    PyQt5 accepts both forms.
    """
    return getattr(getattr(cls, group, cls), member)

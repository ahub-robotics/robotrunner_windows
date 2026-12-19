"""Archivos remotos: Google Drive, OneDrive/SharePoint, SFTP, FTP/FTPS y carpetas locales."""
from .backends import CloudError, Entry
from .executor import CloudExecutor, CloudSettings

__all__ = ["CloudError", "CloudExecutor", "CloudSettings", "Entry"]

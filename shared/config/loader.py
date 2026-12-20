"""
Configuration loader and persistence module.

This module handles loading and saving application configuration from/to disk.
Configuration is stored in ~/Robot/config.json and includes all robot connection
and authentication settings.
"""
import json
import os
import shutil
import socket
import sys
import urllib.request
import ipaddress
from pathlib import Path

# Global configuration paths
user_dir = Path.home() / 'Robot'
user_dir.mkdir(exist_ok=True)
config_file = user_dir / 'config.json'
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_detected_public_ip = None


def detect_machine_ip():
    """Resolve the public IPv4, with the outbound interface as fallback."""
    global _detected_public_ip
    if _detected_public_ip:
        return _detected_public_ip

    try:
        request = urllib.request.Request(
            'https://api.ipify.org',
            headers={'User-Agent': 'RobotRunner/1.0'},
        )
        with urllib.request.urlopen(request, timeout=3) as response:
            candidate = response.read(64).decode('ascii').strip()
        address = ipaddress.ip_address(candidate)
        if address.version == 4:
            _detected_public_ip = str(address)
            return _detected_public_ip
    except Exception:
        pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.connect(('1.1.1.1', 80))
            _detected_public_ip = connection.getsockname()[0]
    except OSError:
        _detected_public_ip = '127.0.0.1'
    return _detected_public_ip


def get_resource_path(relative_path):
    """
    Get absolute path to resource, works for PyInstaller bundled apps.

    When running from PyInstaller bundle, uses _MEIPASS temporary folder.
    Otherwise uses current working directory.

    Args:
        relative_path: Path relative to application root

    Returns:
        str: Absolute path to resource
    """
    # Check if we're running from PyInstaller bundle
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return str(PROJECT_ROOT / relative_path)


def write_to_config(config_data):
    """
    Write configuration data to config file.

    Saves configuration dictionary to ~/Robot/config.json with proper formatting.

    Args:
        config_data: Dictionary with configuration keys/values

    Raises:
        Exception: If file write fails
    """
    try:
        with open(config_file, "w") as file:
            json.dump(config_data, file, indent=4)
    except Exception as e:
        print("Error al escribir en Config.json:", e)


def get_config_data():
    """
    Load configuration data from config file.

    If config file doesn't exist, copies default config.json from application
    resources. Returns dictionary with all configuration values.

    Default values:
        - url: https://robot-console-a73e07ff7a0d.herokuapp.com/
        - token: None
        - machine_id: None
        - license_key: None
        - folder: ~/Robot/Robots
        - ip: Auto-detected via ifconfig.me
        - port: 8088
        - tunnel_subdomain: Empty string
        - tunnel_id: Empty string (must be configured per machine)

    Returns:
        dict: Configuration dictionary with all settings
    """
    kwargs = {}

    # Create config file from template if it doesn't exist
    if not os.path.isfile(config_file):
        shutil.copyfile(get_resource_path('config.json'), config_file)

    with open(config_file, 'r', encoding='utf-8-sig') as file:
        data = file.read()

    if data:
        json_data = json.loads(data)
        kwargs['url'] = json_data.get('url', "https://robot-console-a73e07ff7a0d.herokuapp.com/")
        kwargs['token'] = json_data.get('token', None)
        kwargs['machine_id'] = json_data.get('machine_id', None)
        kwargs['license_key'] = json_data.get('license_key', None)
        kwargs['folder'] = json_data.get('folder', f"{user_dir}/Robots")
        configured_ip = str(json_data.get('ip', '') or '').strip()
        kwargs['ip'] = (
            detect_machine_ip()
            if configured_ip in ('', '0.0.0.0', '::')
            else configured_ip
        )
        kwargs['port'] = json_data.get('port', "8088")
        kwargs['http_port'] = json_data.get(
            'http_port', int(json_data.get('port', 8088)) + 1
        )
        kwargs['enable_http'] = json_data.get('enable_http', True)
        kwargs['tunnel_subdomain'] = json_data.get('tunnel_subdomain', '')
        # IMPORTANTE: NO usar tunnel_id compartido por defecto
        # Cada máquina debe tener su propio tunnel_id configurado en config.json
        kwargs['tunnel_id'] = json_data.get('tunnel_id', '')
        kwargs['use_rdp_session'] = json_data.get('use_rdp_session', False)
        kwargs['rdp_windows_user'] = json_data.get('rdp_windows_user', '')

    return kwargs


# Alias for backward compatibility with existing code
save_config_data = write_to_config

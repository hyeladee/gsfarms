from .settings import *

PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


# Quick Test code
"""
python manage.py test --settings=config.settings_test --parallel 3
"""

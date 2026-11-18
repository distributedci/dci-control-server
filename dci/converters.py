from werkzeug.routing import BaseConverter


class CertificationIdConverter(BaseConverter):
    regex = r"[A-Za-z0-9_-]{1,32}"

class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def not_found():
    return DomainError(404, "NOT_FOUND", "资源不存在")

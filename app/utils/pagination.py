"""Simple reusable pagination helper."""


def offset_for(page: int, size: int) -> int:
    if page < 1 or size < 1:
        raise ValueError("page and size must be positive")
    return (page - 1) * size

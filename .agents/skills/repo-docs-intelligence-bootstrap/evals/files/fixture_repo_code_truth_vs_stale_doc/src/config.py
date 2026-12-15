from dataclasses import dataclass


@dataclass(frozen=True)
class Config:
    port: int = 8080
    strict_mode: bool = True

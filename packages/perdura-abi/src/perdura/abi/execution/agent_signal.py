"""Process termination vocabulary shared by sandbox diagnostics and the Host."""

from enum import IntEnum


class AgentSignal(IntEnum):
    SUCCESS = 0
    INFRA_ERROR = 1
    SIGINT = 2
    SIGILL = 4
    SIGTRAP = 5
    SIGABRT = 6
    SIGUSR1 = 10
    SIGKILL = 9
    SIGSEGV = 11
    SIGUSR2 = 12
    SIGPIPE = 13
    SIGALRM = 14
    SIGTERM = 15
    SIGSTOP = 17
    SIGCONT = 18
    SIGXCPU = 24
    SIGXFSZ = 25
    MAX_STEPS = 100
    MAX_TOKENS = 101
    USER_ERROR = 102
    MEMORY_LIMIT = 103
    RESTART = 200

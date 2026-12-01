from . import aws, azure, nebius, runpod, vast

REGISTRY = {
    "nebius": nebius,
    "vast": vast,
    "azure": azure,
    "aws": aws,
    "runpod": runpod,
}

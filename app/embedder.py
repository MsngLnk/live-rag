from typing import Protocol
from fastembed import TextEmbedding


class Embedder(Protocol):
    dim: int

    def embed_one(self, text: str) -> list[float]: ...


class FastEmbedder:
    def __init__(self, model_name: str, dim: int = 384) -> None:
        self.dim = dim
        # Downloads once to local cache, then runs quantized ONNX in-process on CPU
        self._model = TextEmbedding(model_name=model_name)

    def embed_one(self, text: str) -> list[float]:
        vec = next(self._model.embed([text]))
        return vec.tolist()
    
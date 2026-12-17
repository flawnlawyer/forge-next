import threading

import pytest

from forge.contracts.errors import AdmissionDenied, ModelUnavailable, ValidationError
from forge.contracts.protocols import AdmissionController
from forge.contracts.types import AdmissionDecision, ModelInfo, ResourceBudget
from forge.models import ModelManager, OllamaProvider, ScriptedProvider


class FakeAdmission:
    def __init__(self, admit=True, limit=None):
        self.budget = ResourceBudget()
        self.admit_all = admit
        self.limit = limit
        self.requests = []
        self.outstanding = {}
        self.released = []
        self._n = 0

    def admit(self, request):
        self.requests.append(request)
        used = sum(r.memory_bytes for r in self.outstanding.values())
        if not self.admit_all or (self.limit is not None and used + request.memory_bytes > self.limit):
            return AdmissionDecision(admitted=False, reason="memory", retry_after_s=2.0)
        self._n += 1
        t = "t%d" % self._n
        self.outstanding[t] = request
        return AdmissionDecision(admitted=True, ticket=t)

    def release(self, ticket):
        self.released.append(ticket)
        self.outstanding.pop(ticket, None)

    def recommended_threads(self):
        return 2


class FakeStore:
    def __init__(self):
        self.models = []

    def put_model(self, info):
        self.models.append(ModelInfo.from_dict(info.to_dict()))


class SizedScripted(ScriptedProvider):
    def describe(self, model):
        info = super().describe(model)
        info.size_bytes = 1000
        info.est_memory_bytes = None
        info.parameter_size = "1B"
        return info


def test_fake_admission_matches_protocol():
    assert isinstance(FakeAdmission(), AdmissionController)


def test_ensure_loaded_admission_and_store():
    p, adm, st = SizedScripted(), FakeAdmission(), FakeStore()
    m = ModelManager(p, admission=adm, store=st)
    info = m.ensure_loaded("a")
    assert info.loaded and p.loaded_models() == ["a"]
    req = adm.requests[0]
    assert req.tag == "model" and req.exclusive is False and req.memory_bytes == info.est_memory_bytes > 1000
    assert st.models[-1].name == "a" and st.models[-1].loaded
    assert m.ensure_loaded("a") is info and len(adm.requests) == 1  # cached, no re-admission


def test_lru_eviction_releases_ticket():
    p, adm, st = SizedScripted(), FakeAdmission(), FakeStore()
    m = ModelManager(p, admission=adm, store=st, max_loaded=2)
    m.ensure_loaded("a")
    m.ensure_loaded("b")
    m.ensure_loaded("a")             # a becomes most recent
    m.ensure_loaded("c")             # evicts b
    assert m.loaded() == ["a", "c"] and sorted(p.loaded_models()) == ["a", "c"]
    assert adm.released == ["t2"]
    assert any(x.name == "b" and not x.loaded for x in st.models)
    m.unload_all()
    assert m.loaded() == [] and p.loaded_models() == [] and not adm.outstanding


def test_admission_denied():
    p, adm = SizedScripted(), FakeAdmission(admit=False)
    m = ModelManager(p, admission=adm)
    with pytest.raises(AdmissionDenied) as ei:
        m.ensure_loaded("a")
    assert ei.value.retry_after_s == 2.0 and ei.value.retryable
    assert p.loaded_models() == [] and m.loaded() == []


def test_eviction_happens_before_admission():
    p = SizedScripted()
    probe = ModelManager(SizedScripted()).ensure_loaded("x").est_memory_bytes
    adm = FakeAdmission(limit=int(probe * 1.5))  # room for one model only
    m = ModelManager(p, admission=adm, max_loaded=1)
    m.ensure_loaded("a")
    m.ensure_loaded("b")
    assert m.loaded() == ["b"]


def test_load_failure_releases_ticket(fake_ollama):
    adm = FakeAdmission()
    m = ModelManager(OllamaProvider(fake_ollama.url), admission=adm)
    with pytest.raises(ModelUnavailable):
        m.ensure_loaded("missing:1b")      # describe fails -> no admission at all
    assert adm.requests == []

    class FailingLoad(SizedScripted):
        def load(self, model):
            raise ModelUnavailable("nope")
    m2 = ModelManager(FailingLoad(), admission=adm)
    with pytest.raises(ModelUnavailable):
        m2.ensure_loaded("a")
    assert adm.released == ["t1"] and not adm.outstanding


def test_with_ollama_fake(fake_ollama):
    p = OllamaProvider(fake_ollama.url)
    m = ModelManager(p, max_loaded=1)
    info = m.ensure_loaded("qwen2.5-coder:1.5b")
    assert info.est_memory_bytes > info.size_bytes and "code" in info.capabilities
    m.ensure_loaded("llava:latest")
    assert p.loaded_models() == ["llava:latest"]
    m.unload_all()
    assert p.loaded_models() == []


def test_validation():
    with pytest.raises(ValidationError):
        ModelManager(ScriptedProvider(), max_loaded=0)
    with pytest.raises(ValidationError):
        ModelManager(ScriptedProvider()).ensure_loaded("")


def test_thread_safety_never_exceeds_max():
    peak = []

    class Tracking(SizedScripted):
        def load(self, model):
            super().load(model)
            peak.append(len(self.loaded_models()))

    p = Tracking()
    m = ModelManager(p, admission=FakeAdmission(), max_loaded=2)
    names = ["m%d" % i for i in range(5)]

    def run(k):
        for i in range(20):
            m.ensure_loaded(names[(i + k) % 5])

    ts = [threading.Thread(target=run, args=(k,)) for k in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(20)
    assert max(peak) <= 2 and len(m.loaded()) <= 2

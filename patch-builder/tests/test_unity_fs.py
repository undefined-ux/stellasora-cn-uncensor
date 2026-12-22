from types import SimpleNamespace as NS

import pytest

from stella_builder import unity_fs as fs


def test_readers_do_not_survive_exception_or_escape_scope(monkeypatch):
    monkeypatch.setattr(fs.UnityPy, "load", lambda _: object())
    with pytest.raises(RuntimeError):
        with fs.bundle_read_scope():
            first = fs._read_bundle(b"a")
            assert fs._read_bundle(b"a") is first
            assert fs._read_bundle(b"b") is not first
            raise RuntimeError
    with fs.bundle_read_scope():
        assert fs._read_bundle(b"a") is not first


def test_pptr_scan_keeps_missing_and_dynamic_schemas_and_mixed_arrays(monkeypatch):
    def schema(name, kind):
        return NS(traverse=lambda: iter([NS(m_Name=name, m_Type=kind)]))

    def obj(node, pid):
        def read():
            if pid == 0:
                pytest.fail("scalar-only object should not be deserialized")
            return {"array": [1, "text", [], {"m_FileID": 1, "m_PathID": pid}]}
        return NS(serialized_type=NS(node=node), read_typetree=read)

    known = schema("m_FileID", "int")
    objects = {
        0: obj(schema("m_Count", "int"), 0),
        1: obj(known, 100),
        2: obj(known, 200),
        3: obj(None, 300),
        4: obj(schema("data", "ReferencedObject"), 400),
    }
    sf = NS(objects=objects, externals=[NS(path="archive:/CAB-other/path")])
    monkeypatch.setattr(fs.UnityPy, "load", lambda _: NS(file=NS(files={"CAB-local": sf})))
    result = fs.inspect_bundle_pptrs("test", b"bundle")
    assert result.own_path_ids == frozenset(objects)
    assert result.external_refs == {"CAB-other": frozenset([100, 200, 300, 400])}


def test_pair_decoder_releases_both_images_and_partial_failures(monkeypatch):
    active = []
    loads = []

    def read(pid):
        if pid == 12:
            raise ValueError("unsupported codec")
        active.append(pid)
        return NS(image=NS(close=lambda: active.remove(pid)))

    def load(data):
        loads.append(data)
        ids = [1, 2] if data == b"cn" else [11, 12]
        return NS(objects=[NS(type=NS(name="Texture2D"), path_id=i, read=lambda i=i: read(i)) for i in ids])

    monkeypatch.setattr(fs.UnityPy, "load", load)
    with fs.bundle_read_scope():
        fs._read_bundle(b"cn")
        decoder = fs.TexturePairDecoder(b"cn", b"intl")
        assert not active
        with decoder.open(1, 11) as pair:
            assert pair and active == [1, 11]
        assert not active
        with decoder.open(2, 12) as pair:
            assert pair is None
        assert not active
        with pytest.raises(RuntimeError):
            with decoder.open(1, 11):
                raise RuntimeError("comparison failed")
        assert not active
    assert loads == [b"cn", b"intl"]

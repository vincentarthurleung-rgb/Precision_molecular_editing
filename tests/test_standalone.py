"""Standalone ownership, copied-client behavior and cache-relocation boundaries."""
from pathlib import Path
import ast,json,sys
import httpx
import pytest
from precision_molecular_editing._vendor.client_factory import build_json_client_from_config
from precision_molecular_editing._vendor.json_response import parse_json_object_response, GenericJSONResponseError
from precision_molecular_editing._vendor.relocation import model_policy_source
from precision_molecular_editing import model


def test_runtime_has_no_external_application_imports():
    root=Path(model.__file__).parent
    for file in root.rglob('*.py'):
        for node in ast.walk(ast.parse(file.read_text())):
            if isinstance(node,ast.Import):assert all(not x.name.startswith('code_engine') for x in node.names),file
            if isinstance(node,ast.ImportFrom):assert not (node.module or '').startswith('code_engine'),file
    assert not any(x=='code_engine' or x.startswith('code_engine.') for x in sys.modules)


def test_copied_client_retains_usage_and_raw_receipt_without_network(monkeypatch):
    from precision_molecular_editing._vendor import deepseek_client
    monkeypatch.setenv('DEEPSEEK_API_KEY','local-test-key-not-a-real-key')
    calls=[];raw=[]
    def post(url,content,headers,**kw):
        request=json.loads(content);calls.append(request)
        return httpx.Response(200,request=httpx.Request('POST',url),json={'choices':[{'message':{'content':'{"packet":{"observed":true}}'},'finish_reason':'stop'}],'usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    monkeypatch.setattr(deepseek_client.httpx,'post',post)
    client=build_json_client_from_config('deepseek','deepseek-flash',max_retries=0)
    result=client.extract_json_result([{'role':'user','content':'bounded evidence'}],max_tokens=64,max_retries=0,thinking_mode='disabled',raw_response_sink=raw.append)
    assert result.payload=={'packet':{'observed':True}}
    assert result.usage['total_tokens']==5 and len(calls)==1 and raw
    assert calls[0]['model']=='deepseek-flash' and calls[0]['max_tokens']==64


def test_copied_json_parser_does_not_silently_accept_extra_objects():
    with pytest.raises(GenericJSONResponseError):parse_json_object_response('{"a":1}{"a":2}')


def test_paid_policy_alias_only_applies_to_exact_relocation(tmp_path):
    current=Path(model.__file__).read_text();copy=tmp_path/'model.py';copy.write_text(current)
    previous=model_policy_source(copy)
    assert previous==Path(model.__file__).with_name('_policy_sources').joinpath('model_v1.source.txt').read_text()
    copy.write_text(current+'\n# real implementation changed\n')
    assert model_policy_source(copy)==copy.read_text() and model_policy_source(copy)!=previous

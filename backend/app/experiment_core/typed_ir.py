from __future__ import annotations

import copy
import random
from dataclasses import dataclass
from typing import Iterable

from app.brain.vendor_path import ensure_vendor_path

ensure_vendor_path()
import validator as V  # noqa: E402

SCALAR="SCALAR"; VECTOR="VECTOR"; GROUP="GROUP"; BOOL="BOOL"; NUMBER="NUMBER"; STRING="STRING"; UNKNOWN="UNKNOWN"


def serialize(node) -> str:
    if isinstance(node,V.Num): return node.raw
    if isinstance(node,V.Str): return node.raw
    if isinstance(node,V.Ident): return node.name
    if isinstance(node,V.KwArg): return f"{node.name}={serialize(node.value)}"
    if isinstance(node,V.Call): return f"{node.name}({', '.join(serialize(x) for x in node.args)})"
    if isinstance(node,V.Unary): return f"{node.op}({serialize(node.operand)})"
    if isinstance(node,V.BinOp): return f"({serialize(node.left)} {node.op} {serialize(node.right)})"
    if isinstance(node,V.Seq): return "; ".join(serialize(x) for x in node.statements)
    raise TypeError(type(node).__name__)


def _field_types(fields:Iterable[dict])->dict[str,str]:
    return {str(f.get("id")):str(f.get("type") or "MATRIX").upper() for f in fields if f.get("id")}


def infer_type(node, fields:Iterable[dict], groups:Iterable[str]=(), operator_contracts:dict[str,dict]|None=None) -> str:
    types=_field_types(fields); groups=set(groups)
    if isinstance(node,V.Num):return NUMBER
    if isinstance(node,V.Str):return STRING
    if isinstance(node,V.Ident):
        if node.name in groups:return GROUP
        return VECTOR if types.get(node.name)=="VECTOR" else SCALAR if node.name in types else UNKNOWN
    if isinstance(node,V.KwArg):return infer_type(node.value,fields,groups,operator_contracts)
    if isinstance(node,V.Unary):
        return BOOL if node.op=="!" else infer_type(node.operand,fields,groups,operator_contracts)
    if isinstance(node,V.BinOp):
        return BOOL if node.op in {">","<",">=","<=","==","!=","&&","||"} else SCALAR
    if isinstance(node,V.Call):
        n=node.name.lower()
        contract=(operator_contracts or {}).get(n) or (operator_contracts or {}).get(node.name)
        declared=str((contract or {}).get("return_type") or "").upper()
        if declared in {SCALAR,VECTOR,GROUP,BOOL,NUMBER,STRING}:return declared
        if n in {"bucket","densify","group_cartesian_product"}:return GROUP
        if n in {"and","or","not","equal","not_equal","greater","greater_equal","less","less_equal"}:return BOOL
        if n.startswith("vec_"):return SCALAR
        return SCALAR
    return UNKNOWN


def _children(node):
    if isinstance(node,V.Call):return list(enumerate(node.args))
    if isinstance(node,V.KwArg):return [("value",node.value)]
    if isinstance(node,V.Unary):return [("operand",node.operand)]
    if isinstance(node,V.BinOp):return [("left",node.left),("right",node.right)]
    if isinstance(node,V.Seq):return list(enumerate(node.statements))
    return []


def collect(expression:str,fields:list[dict],groups:Iterable[str]=(),operator_contracts:dict[str,dict]|None=None) -> list[dict]:
    root=V.parse(expression); out=[]
    def walk(node,path=()):
        out.append({"path":path,"node":node,"type":infer_type(node,fields,groups,operator_contracts),"text":serialize(node)})
        for key,child in _children(node):walk(child,path+(key,))
    walk(root);return out


def _get(root,path):
    node=root
    for key in path:
        if isinstance(key,int):
            node=node.args[key] if isinstance(node,V.Call) else node.statements[key]
        else:node=getattr(node,key)
    return node


def replace(root,path,new_node):
    if not path:return copy.deepcopy(new_node)
    root=copy.deepcopy(root); parent=_get(root,path[:-1]); key=path[-1]
    if isinstance(key,int):
        if isinstance(parent,V.Call):parent.args[key]=copy.deepcopy(new_node)
        else:parent.statements[key]=copy.deepcopy(new_node)
    else:setattr(parent,key,copy.deepcopy(new_node))
    return root


def typed_crossover(left:str,right:str,fields:list[dict],rng:random.Random,groups:Iterable[str]=(),operator_contracts:dict[str,dict]|None=None) -> tuple[str,str]:
    la=[x for x in collect(left,fields,groups,operator_contracts) if x["path"]]
    rb=[x for x in collect(right,fields,groups,operator_contracts) if x["path"]]
    compatible=[(a,b) for a in la for b in rb if a["type"]==b["type"] and a["type"] not in {UNKNOWN,NUMBER,STRING} and a["text"]!=b["text"]]
    if not compatible:return left,"typed crossover unavailable"
    a,b=rng.choice(compatible); root=V.parse(left); out=replace(root,a["path"],b["node"])
    return serialize(out),f"typed crossover ({a['type'].lower()}) {a['text']}→{b['text']}"


def mutate(expression:str,fields:list[dict],kind:str,rng:random.Random,*,groups:list[str],windows:list[int],direction:dict,operator_alternatives:dict[str,list[str]],operator_shape=None)->tuple[str,str,bool]:
    try:root=V.parse(expression)
    except Exception:return expression,"parse unavailable",False
    contracts={str(x.get("name") or "").lower():x for x in (direction.get("operator_atlas") or []) if x.get("name")}
    nodes=collect(expression,fields,groups,contracts); field_types=_field_types(fields)
    if kind=="horizon":
        candidates=[]
        for item in nodes:
            node=item["node"]
            if isinstance(node,V.Call) and node.name.startswith("ts_"):
                positional=[(i,a) for i,a in enumerate(node.args) if not isinstance(a,V.KwArg)]
                if len(positional)>=2 and isinstance(positional[1][1],V.Num) and positional[1][1].is_int:candidates.append((item,positional[1][0],positional[1][1]))
        if candidates:
            item,argidx,num=rng.choice(candidates);pool=[int(x) for x in windows if int(x)>0 and int(x)!=int(num.value)]
            if pool:
                call=copy.deepcopy(item["node"]);new=rng.choice(pool);call.args[argidx]=V.Num(str(new));return serialize(replace(root,item["path"],call)),f"horizon {num.raw}→{new}",True
    if kind=="field":
        used=[x for x in nodes if isinstance(x["node"],V.Ident) and x["node"].name in field_types]
        if used:
            item=rng.choice(used);old=item["node"].name;forbidden=set(direction.get("forbidden_fields",[]));pool=[f for f,t in field_types.items() if f!=old and f not in forbidden and t==field_types[old]]
            if pool:
                new=rng.choice(pool);return serialize(replace(root,item["path"],V.Ident(new))),f"field {old}→{new}",True
    if kind=="operator":
        atlas=direction.get("operator_atlas") or []; fam={x.get("name"):x.get("family") for x in atlas}; by={x.get("name"):x for x in atlas};allowed=set(direction.get("operators") or [])
        calls=[x for x in nodes if isinstance(x["node"],V.Call)]
        rng.shuffle(calls)
        for item in calls:
            old=item["node"].name; pool=list(operator_alternatives.get(old,[]))
            if old in fam:
                oldshape=operator_shape(by[old]) if operator_shape else None
                pool += [x["name"] for x in atlas if x.get("family")==fam[old] and x.get("name")!=old and (operator_shape(x)==oldshape if operator_shape else True)]
            pool=list(dict.fromkeys(x for x in pool if not allowed or x in allowed))
            if pool:
                call=copy.deepcopy(item["node"]);new=rng.choice(pool);call.name=new;return serialize(replace(root,item["path"],call)),f"operator {old}→{new}",True
    if kind=="group":
        ids=[x for x in nodes if isinstance(x["node"],V.Ident) and x["node"].name in groups]
        if ids:
            item=rng.choice(ids);old=item["node"].name;pool=[g for g in groups if g!=old]
            if pool:
                new=rng.choice(pool);return serialize(replace(root,item["path"],V.Ident(new))),f"group {old}→{new}",True
    if kind=="sign":
        if isinstance(root,V.Unary) and root.op=="-":return serialize(root.operand),"invert expected sign",True
        return serialize(V.Unary("-",root)),"invert expected sign",True
    if kind=="normalize":
        op=rng.choice(["rank","zscore","scale"]);return serialize(V.Call(op,[root])),f"normalize with {op}",True
    if kind=="smooth":
        op=rng.choice(["ts_mean","ts_median"]);w=rng.choice(windows);return serialize(V.Call(op,[root,V.Num(str(w))])),f"smooth with {op} over {w}",True
    if kind=="difference":
        op=rng.choice(["ts_delta","ts_av_diff"]);w=rng.choice(windows);return serialize(V.Call(op,[root,V.Num(str(w))])),f"difference with {op} over {w}",True
    if kind=="simplify" and isinstance(root,V.Call):
        positional=[x for x in root.args if not isinstance(x,V.KwArg)]
        if positional:return serialize(positional[0]),f"simplify by removing {root.name}",True
    return expression,"typed mutation unavailable",False

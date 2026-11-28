# -*- coding: utf-8 -*-
"""Typed, loss-minimising BigWorld Packed XML round-trip.

Unlike the SEQ-oriented writer, this retains the resource's original name
 dictionary, field types and unchanged byte payloads. No bpy dependency.
"""
import base64
import io
import re
import struct
import xml.etree.ElementTree as ET

MAGIC = b'EN\xa1b'
MAX_END = 0x0fffffff
_XMLREF = 'xmlns:xmlref'
_XMLREF_SAFE = '__wot_xmlref_declaration__'
_XMLREF_RE = re.compile(r'(<\s*/?\s*)xmlns:xmlref(?=\s|>)')


def _from_editor_xml(text):
    # BigWorld uses an ELEMENT literally named 'xmlns:xmlref'. This is NOT an
    # XML namespace declaration and cannot be parsed by Python ElementTree.
    # Substitute only tag identifiers; never edit its string value.
    text = _XMLREF_RE.sub(lambda m: m.group(1) + _XMLREF_SAFE, text)
    root = ET.fromstring(text)
    for node in root.iter():
        if node.tag == _XMLREF_SAFE:
            node.tag = _XMLREF
    return root


def _u16(stream):
    b = stream.read(2)
    if len(b) != 2: raise ValueError('Truncated Packed XML count/index')
    return struct.unpack('<H', b)[0]


def _u32(stream):
    b = stream.read(4)
    if len(b) != 4: raise ValueError('Truncated Packed XML descriptor')
    return struct.unpack('<I', b)[0]


class Node:
    __slots__ = ('tag', 'kind', 'raw', 'children', 'own_kind')
    def __init__(self, tag, kind, raw=b'', children=(), own_kind=1):
        self.tag = tag
        self.kind = kind
        self.raw = raw
        self.children = list(children)
        self.own_kind = own_kind


def _parse_container(stream, tags):
    num = _u16(stream)
    if num > 65535: raise ValueError('Too many Packed XML children')
    self_descriptor = _u32(stream)
    specs=[]
    prev=self_descriptor & MAX_END
    for _ in range(num):
        idx = _u16(stream)
        desc = _u32(stream)
        if idx >= len(tags): raise ValueError('Packed XML dictionary index outside dictionary')
        end = desc & MAX_END
        if end < prev: raise ValueError('Non-monotonic Packed XML descriptors')
        specs.append((tags[idx],desc >> 28,end-prev))
        prev=end
    own_size=self_descriptor & MAX_END
    if own_size > 64*1024*1024:raise ValueError('Unexpectedly large element payload')
    own=stream.read(own_size)
    if len(own)!=own_size:raise ValueError('Truncated element text')
    children=[]
    for name, kind, size in specs:
        begin=stream.tell()
        if kind == 0:
            child=_parse_container(stream,tags)
            child.tag=name
            if stream.tell()-begin!=size:
                raise ValueError('Packed XML nested element size mismatch')
        else:
            raw=stream.read(size)
            if len(raw)!=size: raise ValueError('Truncated field payload')
            child=Node(name,kind,raw)
        children.append(child)
    node=Node('',0,own,children,own_kind=self_descriptor >> 28)
    return node


def read_packed(source):
    if source[:4]!=MAGIC: raise ValueError('Not a BigWorld Packed XML')
    stream=io.BytesIO(source)
    stream.seek(4)
    variant=stream.read(1)
    tags=[]
    while True:
        name=bytearray()
        while True:
            b=stream.read(1)
            if not b:raise ValueError('Unterminated Packed XML dictionary')
            if b==b'\0':break
            name.extend(b)
        if not name:break
        tags.append(name.decode('utf-8'))
        if len(tags)>65535: raise ValueError('Dictionary too large')
    doc=_parse_container(stream,tags)
    doc.tag='root'
    if stream.tell()!=len(source):
        raise ValueError('Unexpected trailing Packed XML data')
    return variant, tags, doc


def _decode_number(data):
    if not data:return '0'
    n=len(data)
    if n==1:return str(struct.unpack('<b', data)[0])
    if n in (2,4,8):return str(int.from_bytes(data,'little',signed=False))
    raise ValueError('Unknown Packed XML integer width: '+str(n))


def _float_list(raw):
    if len(raw)%4:raise ValueError('Invalid float field width')
    return [str(struct.unpack_from('<f',raw,i)[0]) for i in range(0,len(raw),4)]



def _leaf_text(kind, raw):
    if kind==1:return raw.decode('utf-8')
    if kind==2:return _decode_number(raw)
    if kind==3:return ' '.join(_float_list(raw))
    if kind==4:return 'true' if raw[:1]==b'\x01' else 'false'
    if kind==5:return base64.b64encode(raw).decode('ascii')
    if kind==0 and not raw:return None
    raise ValueError('Unknown own DataSection value type: '+str(kind))

def _as_element(node):
    element=ET.Element(node.tag)
    if node.kind==0:
        # BigWorld containers can have both an own typed value AND children.
        element.text = _leaf_text(node.own_kind, node.raw)
        for child in node.children:
            element.append(_as_element(child))
    elif node.kind==1:
        element.text=node.raw.decode('utf-8')
    elif node.kind==2:
        element.text=_decode_number(node.raw)
    elif node.kind==3:
        values=_float_list(node.raw)
        if len(values)==12:
            for i in range(4):
                row=ET.SubElement(element,'row'+str(i))
                row.text=' '.join(values[i*3:i*3+3])
        else:
            element.text=' '.join(values)
    elif node.kind==4:
        element.text='true' if node.raw[:1] == b'\x01' else 'false'
    elif node.kind==5:
        element.text=base64.b64encode(node.raw).decode('ascii')
    else:
        raise ValueError('Unknown Packed XML type '+str(node.kind))
    return element


def _normal_text(t):
    return (t or '').strip()


def _semantically_same(old,new):
    if old.tag != new.tag:
        return False
    if old.kind == 3 and len(old.raw)==48:
        if len(new)!=4 or [x.tag for x in new]!=['row0','row1','row2','row3']:
            return False
        want=_float_list(old.raw)
        got=[]
        for c in new:
            got.extend(_normal_text(c.text).split())
        return got==want
    if old.kind == 0:
        if _normal_text(_leaf_text(old.own_kind,old.raw)) != _normal_text(new.text):return False
        if len(old.children)!=len(new):return False
        return all(_semantically_same(a,b) for a,b in zip(old.children,new))
    if len(new):return False
    return _normal_text(_as_element(old).text)==_normal_text(new.text)


def _changed_payload(old, new):
    text=_normal_text(new.text)
    if old.kind==1:
        return (new.text or '').encode('utf-8')
    if old.kind==2:
        value=int(text, 10)
        n=len(old.raw)
        if n==0:n=1
        if n==1:
            if not -128<=value<=127:
                n=2 if value>=0 else 1
        elif value<0:
            raise ValueError('BigWorld unsigned integer field cannot store negative value')
        while n<8 and value >= (1<<(n*8)):
            n={1:2,2:4,4:8}[n]
        return int(value).to_bytes(n,'little',signed=(n==1)) if value else b''
    if old.kind==3:
        if len(old.raw)==48:
            if [c.tag for c in new]!=['row0','row1','row2','row3']:
                raise ValueError('Matrix field needs row0..row3')
            floats=[float(n) for child in new for n in _normal_text(child.text).split()]
        else:
            floats=[float(n) for n in text.replace(',',' ').split()]
        if len(floats)!=len(old.raw)//4:raise ValueError('Cannot change float vector length in-place')
        return b''.join(struct.pack('<f',v) for v in floats)
    if old.kind==4:
        if text.lower() in ('true','1'):return b'\x01' if old.raw else b'\x01'
        if text.lower() in ('false','0'):return b'' if not old.raw else b'\x00'
        raise ValueError('Invalid boolean value '+repr(text))
    if old.kind==5:
        return base64.b64decode(text,validate=True)
    raise ValueError('Unsupported original Packed XML type')


def _infer_new_node(e):
    if len(e):
        return Node(e.tag,0,(e.text or '').strip().encode('utf-8'),
                    [_infer_new_node(c) for c in e])
    text=_normal_text(e.text)
    if text.lower() in ('true','false'):
        return Node(e.tag,4,b'\x01' if text.lower()=='true' else b'')
    # Without a schema a numeric-looking string may be a RESOURCE ID or a
    # string field. Default to string rather than quietly changing semantics.
    return Node(e.tag,1,(e.text or '').encode('utf-8'))


def _merge_nodes(old,edited):
    if _semantically_same(old,edited):
        return old
    if old.kind==0:
        names={}
        for child in old.children:
            names.setdefault(child.tag,[]).append(child)
        new_children=[]
        for element in edited:
            matches=names.get(element.tag,[])
            oldchild=matches.pop(0) if matches else None
            new_children.append(_merge_nodes(oldchild,element) if oldchild else _infer_new_node(element))
        own = old.raw if _normal_text(_leaf_text(old.own_kind,old.raw))==_normal_text(edited.text) else _changed_payload(Node(old.tag,old.own_kind,old.raw),edited)
        return Node(old.tag,0,own,new_children,own_kind=old.own_kind)
    if len(edited) and not(old.kind==3 and len(old.raw)==48):
        raise ValueError('Cannot change a typed leaf into a container: '+old.tag)
    return Node(old.tag,old.kind,_changed_payload(old,edited))


def _pack_container(node, names):
    blocks=[]
    desc=[]
    end=len(node.raw)
    for child in node.children:
        if child.tag not in names: names[child.tag]=len(names)
        if child.kind==0:
            payload=_pack_container(child,names)
        else:
            payload=child.raw
        end+=len(payload)
        if end>MAX_END:raise ValueError('Packed XML element exceeds descriptor length')
        desc.append((names[child.tag],child.kind,end))
        blocks.append(payload)
    out=bytearray(struct.pack('<HI',len(desc),(node.own_kind<<28)|len(node.raw)))
    for name,kind,offset in desc:
        out.extend(struct.pack('<HI',name,(kind<<28)|offset))
    out.extend(node.raw)
    for p in blocks:out.extend(p)
    return bytes(out)


def pack_edited(source, text):
    """Return exact original bytes when unchanged, typed binary when edited."""
    variant,tags,original=read_packed(source)
    edited=_from_editor_xml(text)
    if edited.tag!='root':raise ValueError('Packed XML root must be <root>')
    if _semantically_same(original,edited):return source
    updated=_merge_nodes(original,edited)
    names={tag:i for i,tag in enumerate(tags)}
    # Build dictionary including appended tags before encoding the body.
    def collect(node):
        for c in node.children:
            if c.tag not in names:names[c.tag]=len(names)
            collect(c)
    collect(updated)
    if len(names)>65535:raise ValueError('Packed XML dictionary overflow')
    index_tags=[None]*len(names)
    for key,i in names.items():index_tags[i]=key
    dictionary=b''.join(s.encode('utf-8')+b'\x00' for s in index_tags)+b'\x00'
    packed=MAGIC+variant+dictionary+_pack_container(updated,names)
    # Re-validate generated output before ever allowing it to be exported.
    _,_,verify=read_packed(packed)
    if not _semantically_same(verify,edited):
        raise ValueError('Packed XML structural validation failed; refusing to write')
    return packed


def editor_text_from_binary(data):
    """Read the same display structure as XmlUnpacker, including xmlref tags."""
    _,_,node=read_packed(data)
    root=_as_element(node)
    try:ET.indent(root,space='    ')
    except AttributeError:pass
    return ET.tostring(root,encoding='unicode')

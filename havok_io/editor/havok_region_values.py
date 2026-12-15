"""Pure Region face group codec and selection rules."""
import colorsys
def encode(tag,interior=0,second=None):
    if second is None:second=interior
    if not 0<=int(tag)<=65535 or interior not in (0,1) or second not in (0,1):raise ValueError('Invalid Surface Tag / Interior')
    return 1+int(tag)+65536*(int(interior)+2*int(second))

def decode(code):
    if not code:return 65535,0,0
    if not 1<=code<=262144:raise ValueError('Invalid Surface group ID')
    k=code-1;return k%65536,(k//65536)&1,(k//131072)&1

def color(code):
    if not code:return (.35,.35,.35,1.)
    return (*colorsys.hsv_to_rgb((.29+code*.61803398875)%1.,.62,.86),1.)

def apply_membership(current,selected,hidden,code,action):
    """Pure face-local rule. Selection is additive/subtractive, not replacement."""
    if hidden:return current,selected
    if action=='ASSIGN' and selected:return code,selected
    if action=='REMOVE' and selected and current==code:return 0,selected
    if action=='SELECT' and current==code:return current,True
    if action=='DESELECT' and current==code:return current,False
    return current,selected



def split_mixed_quad(vertices, code):
    """Native quad diagonal 0--2, in Blender winding. Each triangle gets one bit."""
    v=tuple(vertices);tag,a,b=decode(code)
    if len(v)!=4 or len(set(v))!=4 or a==b:raise ValueError('Expected mixed interior quad')
    return ((v[:3],encode(tag,a)),((v[0],v[2],v[3]),encode(tag,b)))


def uniform_face_code(code):
    """A non-quad cannot encode two independent native triangle flags.
    Use the first bit (same convention as the legacy triangle writer)."""
    tag,a,b=decode(code)
    return encode(tag,a) if a!=b else code

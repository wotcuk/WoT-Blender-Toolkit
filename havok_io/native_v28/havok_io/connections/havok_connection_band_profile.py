"""Experimental explicit-plane band connection profile.
No source DATA or source coefficients. Tolerance and the connection plane
are authoring inputs, not guesses about Havok's native contact search.
Solid convex core geometry supported. Mixed-modulus series compliance is experimental.
"""
import numpy as np
import struct
from .havok_connection_sections import prepare,local_coordinates,shared_section,compound_section
from .havok_connection_angular import angular_tensor,principal
from .havok_connection_stiffness import volume_center,stiffness,bounded_half_word
from .havok_connection_codec import frame


def band_profile(vertices_a,vertices_b,origin,basis,*,half_width,elasticity_a,elasticity_b,flags,user_data=0,radii=None,endpoint_parts=None,centers=None):
    R=frame(basis).copy();o=np.asarray(origin,dtype=float)
    if endpoint_parts is None:
        a=prepare(vertices_a);b=prepare(vertices_b)
        ca,cb=volume_center(a[0]),volume_center(b[0])
    else:
        ca,cb=map(lambda v:np.asarray(v,float),centers)
    if not np.isfinite(half_width) or half_width<0:raise ValueError('Invalid Connection half width')
    widths=np.full(2,float(half_width))
    if radii is not None:
        rr=np.asarray(radii,dtype=float)
        if rr.shape!=(2,) or not np.isfinite(rr).all() or np.any(rr<0):raise ValueError('Invalid Connection radii')
        widths+=rr
    c=(shared_section(local_coordinates(a,o,R),local_coordinates(b,o,R),*widths) if endpoint_parts is None else compound_section(*endpoint_parts,o,R,float(half_width)))
    if c is None:raise ValueError('No positive common section in requested band')
    A=c['area'];o=o+R[:,:2]@np.asarray(c['centroid'])
    J=np.array([[c['ix'],-c['ixy']],[-c['ixy'],c['iy']]])
    vals,U=np.linalg.eigh(J)
    if min(vals)<=0:raise ValueError('Degenerate connection section moments')
    if np.linalg.det(U)<0:U[:,-1]*=-1
    R[:,:2]=R[:,:2]@U; R=frame(R);ix,iy=map(float,vals)
    k,d=stiffness(A,ca,cb,o,R,elasticity_a,elasticity_b)
    words=[bounded_half_word(A),bounded_half_word(k)]
    stored=[struct.unpack('<e',struct.pack('<H',w))[0] for w in words]
    limited=bool(A<2**-24 or A>65504 or k<2**-24 or k>65504)
    # In the saturated case keep angular coefficients consistent with the
    # representable stiffness and area rather than the out-of-range values.
    T=[angular_tensor(R.T@(v-o),stored[0] if limited else A,stored[1] if limited else k,ix,iy) for v in (ca,cb)]
    eig=[principal(t) for t in T]
    if type(flags) is not int or not 0<=flags<=65535 or type(user_data) is not int or not 0<=user_data<=0xffffffff:raise ValueError('Explicit valid flags/user_data required')
    p=dict(elasticity_frames=[v[1].tolist() for v in eig],angular_elasticities=[v[0].tolist() for v in eig],opaque_data=[0,15360,*words],inertia_xx=ix,inertia_yy=iy,flags=flags,user_data=user_data)
    return dict(point=o.tolist(),frame=R.tolist(),profile=p,area=A,stiffness=k,stored_area=stored[0],stored_stiffness=stored[1],range_limited=limited,depths=list(d),tensors=[v.tolist() for v in T],half_width=float(half_width),effective_widths=widths.tolist(),experimental=True)

# -*- coding: utf-8 -*-
from __future__ import annotations
import copy
import math
import time
import numpy as np
from .config import get_config
from .schema_adapter import from_blender
from .renderer import RendererSpec
from .guides import resolved_shape


def curve_value(curve, t, default=1.0):
    if not curve: return default
    if t <= curve[0][0]: return curve[0][1]
    if t >= curve[-1][0]: return curve[-1][1]
    for i in range(1, len(curve)):
        t1,v1=curve[i]
        if t <= t1:
            t0,v0=curve[i-1]
            return v1 if t1==t0 else v0+(v1-v0)*(t-t0)/(t1-t0)
    return curve[-1][1]


def curve_array(curve, ts, default=1.0):
    """Vectorized timeline sampling; avoids one Python curve walk per particle."""
    ts=np.asarray(ts,dtype=np.float32)
    if not curve or ts.size==0:
        return np.full(ts.size,default,dtype=np.float32)
    if len(curve)==1:
        return np.full(ts.size,float(curve[0][1]),dtype=np.float32)
    xp=np.asarray([float(x[0]) for x in curve],dtype=np.float32)
    fp=np.asarray([float(x[1]) for x in curve],dtype=np.float32)
    return np.interp(ts,xp,fp,left=float(fp[0]),right=float(fp[-1])).astype(np.float32,copy=False)


def _matrix_np(obj):
    try: return np.asarray(obj.matrix_world,dtype=np.float64)
    except Exception: return np.eye(4,dtype=np.float64)


def _transform_points(p,m):
    if len(p)==0: return p.astype(np.float32,copy=True)
    return (p @ m[:3,:3].T + m[:3,3]).astype(np.float32)


def _transform_vectors(v,m):
    if len(v)==0: return v.astype(np.float32,copy=True)
    return (v @ m[:3,:3].T).astype(np.float32)


def _orthonormal_basis(axis):
    a=np.asarray(axis,dtype=np.float64)
    n=np.linalg.norm(a)
    if n<1e-9: a=np.array([0.,0.,1.]); n=1.
    a/=n
    helper=np.array([0.,0.,1.]) if abs(a[2])<0.9 else np.array([1.,0.,0.])
    u=np.cross(helper,a); un=np.linalg.norm(u)
    if un<1e-9: u=np.array([1.,0.,0.])
    else: u/=un
    v=np.cross(a,u)
    return a.astype(np.float32),u.astype(np.float32),v.astype(np.float32)


def _orthonormal_bases(axes):
    a=np.asarray(axes,dtype=np.float32).copy()
    if len(a)==0:
        return a,a.copy(),a.copy()
    n=np.linalg.norm(a,axis=1)
    bad=n<1e-8
    if np.any(bad):
        a[bad]=np.array([0,0,1],np.float32); n[bad]=1.0
    a/=n[:,None]
    helper=np.zeros_like(a)
    use_z=np.abs(a[:,2])<0.9
    helper[use_z,2]=1.0
    helper[~use_z,0]=1.0
    u=np.cross(helper,a)
    un=np.linalg.norm(u,axis=1)
    ubad=un<1e-8
    if np.any(ubad):
        u[ubad]=np.array([1,0,0],np.float32); un[ubad]=1.0
    u/=un[:,None]
    v=np.cross(a,u)
    return a.astype(np.float32,copy=False),u.astype(np.float32,copy=False),v.astype(np.float32,copy=False)


class ParticleSystem:
    CACHE_INTERVAL=0.50
    CACHE_MAX=48

    def __init__(self,spec,emitter_obj,system_id,settings_obj=None,instance_obj=None,seed=0,render_spec=None):
        self.base_spec=spec; self.spec=spec; self.emitter_obj=emitter_obj; self.settings_obj=settings_obj; self.instance_obj=instance_obj
        # Keep the last valid emitter transform independently of the Blender Object.
        # The simulation arrays are external NumPy state; deleting the editor emitter
        # must stop future births, not destroy particles that are already alive.
        self._emitter_matrix_cache=_matrix_np(emitter_obj)
        self._emitter_removed=False
        self.render_spec=render_spec if render_spec is not None else RendererSpec(); self.current_render_spec=self.render_spec; self.render_inputs_dirty=True
        self.system_id=str(system_id); self.cfg=get_config(); self.rng=np.random.default_rng((int(seed)^(hash(self.system_id)&0xffffffff))&0xffffffff)
        self.wind_accel=np.zeros(3,dtype=np.float32); self.emitter_velocity_world=np.zeros(3,dtype=np.float32)
        self._trail_steps=0; self.trail_history=None; self.trail_head=None; self.trail_count=None
        self.capacity=self._estimate_capacity(spec); self._alloc(self.capacity)
        if str(getattr(self.render_spec,'renderer_kind','')).upper()=='TRAIL':
            self.ensure_trail_history(getattr(self.render_spec,'trail_steps',8))
        self._spawn_accum=0.; self._time=0.; self._one_time_done=False; self._serial=0
        self.last_step_ms=0.; self._cache=[]; self._next_cache_time=self.CACHE_INTERVAL

    def capture_emitter_matrix(self):
        obj=self.emitter_obj
        if obj is not None:
            self._emitter_matrix_cache=_matrix_np(obj)
        return self._emitter_matrix_cache

    def emitter_matrix(self):
        return self._emitter_matrix_cache

    def emitter_origin(self):
        return np.asarray(self._emitter_matrix_cache[:3,3],dtype=np.float32)

    def has_live_particles(self):
        return bool(np.any(self.alive))

    def note_emitter_removed(self):
        if self.emitter_obj is not None:
            self.capture_emitter_matrix()
        self.emitter_obj=None
        self._emitter_removed=True
        self.emitter_velocity_world[:]=0.0

    def reattach_emitter(self,obj):
        if obj is None:
            return False
        self.emitter_obj=obj
        self._emitter_removed=False
        self.capture_emitter_matrix()
        return True

    def _alloc(self,n):
        self.capacity=int(n); n=self.capacity
        self.pos=np.zeros((n,3),np.float32); self.prev_pos=np.zeros((n,3),np.float32)
        self.radial_vel=np.zeros((n,3),np.float32); self.tangent_vel=np.zeros((n,3),np.float32); self.gravity_vel=np.zeros((n,3),np.float32); self.wind_vel=np.zeros((n,3),np.float32)
        self.age=np.zeros(n,np.float32); self.life=np.ones(n,np.float32); self.delay=np.zeros(n,np.float32); self.gravity=np.zeros(n,np.float32); self.wind_weight=np.zeros(n,np.float32)
        self.base_size=np.ones(n,np.float32); self.render_size=np.ones(n,np.float32); self.angle=np.zeros(n,np.float32); self.angle_speed=np.zeros(n,np.float32)
        self.rot_xyz=np.zeros((n,3),np.float32); self.alive=np.zeros(n,np.bool_); self.birth_serial=np.zeros(n,np.uint32); self.collided=np.zeros(n,np.bool_)
        if getattr(self,'_trail_steps',0)>0:
            self._alloc_trail(self._trail_steps)

    def _alloc_trail(self,steps):
        steps=max(1,min(32,int(steps)))
        self._trail_steps=steps
        self.trail_history=np.zeros((self.capacity,steps,3),np.float32)
        self.trail_head=np.full(self.capacity,-1,np.int16)
        self.trail_count=np.zeros(self.capacity,np.uint8)

    def ensure_trail_history(self,steps):
        steps=max(1,min(32,int(steps)))
        if self.trail_history is None or self._trail_steps!=steps or len(self.trail_head)!=self.capacity:
            self._alloc_trail(steps)
        return self.trail_history

    def clear_trail_history(self):
        if self.trail_history is not None:
            self.trail_head.fill(-1); self.trail_count.fill(0)

    def _record_trail(self,idx):
        if self.trail_history is None or len(idx)==0:
            return
        idx=np.asarray(idx,dtype=np.int64)
        heads=(self.trail_head[idx].astype(np.int32)+1)%self._trail_steps
        self.trail_history[idx,heads]=self.pos[idx]
        self.trail_head[idx]=heads.astype(np.int16)
        self.trail_count[idx]=np.minimum(self.trail_count[idx].astype(np.int16)+1,self._trail_steps).astype(np.uint8)

    def trail_paths(self,idx,steps=None):
        if self.trail_history is None:
            return []
        want=max(1,min(self._trail_steps,int(steps or self._trail_steps)))
        out=[]
        local=bool(self.spec.local_particles)
        m=self.emitter_matrix() if local else None
        for pi in np.asarray(idx,dtype=np.int64):
            cnt=min(want,int(self.trail_count[pi]))
            if cnt<=0:
                out.append(np.empty((0,3),np.float32)); continue
            head=int(self.trail_head[pi]); ids=(head-np.arange(cnt-1,-1,-1,dtype=np.int32))%self._trail_steps
            p=self.trail_history[pi,ids]
            if local: p=_transform_points(p,m)
            out.append(p.astype(np.float32,copy=False))
        return out

    def _estimate_capacity(self,s):
        n=int(max(1.,math.ceil(s.rate))) if s.one_time else int(math.ceil(max(1.,s.rate)*max(.1,s.particle_life_max+s.particle_delay_max)*2.+64))
        return max(16,min(self.cfg.max_particles_per_emitter,n))

    def refresh_spec(self):
        try: new=from_blender(self.settings_obj,self.emitter_obj,self.instance_obj,self.base_spec)
        except Exception: return False
        if new==self.spec: return False
        self.spec=new; cap=self._estimate_capacity(new)
        if cap!=self.capacity: self._alloc(cap)
        self.reset(clear_cache=True); return True

    def reset(self,clear_cache=True):
        self.alive[:]=False; self.age[:]=0.; self.gravity_vel[:]=0.; self.wind_vel[:]=0.; self.collided[:]=False
        self._spawn_accum=0.; self._time=0.; self._one_time_done=False; self._serial=0
        self.clear_trail_history()
        if clear_cache: self._cache=[]
        self._next_cache_time=self.CACHE_INTERVAL

    def _snapshot(self):
        return {
            'time':self._time,'spawn':self._spawn_accum,'one':self._one_time_done,'serial':self._serial,
            'rng':copy.deepcopy(self.rng.bit_generator.state),
            'pos':self.pos.copy(),'prev':self.prev_pos.copy(),'rv':self.radial_vel.copy(),'tv':self.tangent_vel.copy(),'gv':self.gravity_vel.copy(),'wv':self.wind_vel.copy(),
            'age':self.age.copy(),'life':self.life.copy(),'delay':self.delay.copy(),'gravity':self.gravity.copy(),'ww':self.wind_weight.copy(),
            'bs':self.base_size.copy(),'rs':self.render_size.copy(),'ang':self.angle.copy(),'angs':self.angle_speed.copy(),'rot':self.rot_xyz.copy(),
            'alive':self.alive.copy(),'birth':self.birth_serial.copy(),'collided':self.collided.copy(),
        }

    def _restore(self,s):
        self._time=s['time']; self._spawn_accum=s['spawn']; self._one_time_done=s['one']; self._serial=s['serial']; self.rng.bit_generator.state=copy.deepcopy(s['rng'])
        for attr,key in [('pos','pos'),('prev_pos','prev'),('radial_vel','rv'),('tangent_vel','tv'),('gravity_vel','gv'),('wind_vel','wv'),('age','age'),('life','life'),('delay','delay'),('gravity','gravity'),('wind_weight','ww'),('base_size','bs'),('render_size','rs'),('angle','ang'),('angle_speed','angs'),('rot_xyz','rot'),('alive','alive'),('birth_serial','birth'),('collided','collided')]:
            getattr(self,attr)[:] = s[key]
        # Trail history is a renderer cache, not simulation state. Rebuild it as
        # fixed-timestep simulation advances from this checkpoint.
        self.clear_trail_history()
        self._next_cache_time=math.floor(self._time/self.CACHE_INTERVAL+1.)*self.CACHE_INTERVAL

    def _maybe_cache(self):
        if self._time+1e-6 < self._next_cache_time: return
        self._cache.append(self._snapshot())
        if len(self._cache)>self.CACHE_MAX: self._cache=self._cache[-self.CACHE_MAX:]
        self._next_cache_time+=self.CACHE_INTERVAL

    def _emitter_active(self,t):
        s=self.spec
        if self._emitter_removed: return False
        if s.emitter_off or s.element_off: return False
        delay=.5*(s.emitter_delay_min+s.emitter_delay_max)
        if t<delay: return False
        life=max(s.emitter_life_min,s.emitter_life_max)
        return life<=0. or t<=delay+life

    def _free_indices(self,n):
        if n<=0:return np.empty(0,np.int64)
        free=np.flatnonzero(~self.alive)
        if len(free)>=n:return free[:n]
        need=n-len(free); live=np.flatnonzero(self.alive)
        if need>0 and len(live):
            score=self.age[live]/np.maximum(self.life[live],1e-6); old=live[np.argsort(score)[-need:]]
            return np.concatenate((free,old))
        return free

    def _uniform(self,lo,hi,n):
        lo,hi=(lo,hi) if lo<=hi else (hi,lo)
        return self.rng.uniform(lo,hi,n).astype(np.float32) if hi>lo else np.full(n,lo,np.float32)

    def _sample_volume(self,n,shape,dims,base):
        if n<=0:return np.empty((0,3),np.float32)
        q=np.zeros((n,3),np.float32)
        shape=shape.upper()
        if shape=='POINT': pass
        elif shape=='BOX': q=(self.rng.random((n,3),dtype=np.float32)-.5)*dims
        elif shape=='SPHERE':
            d=self.rng.normal(size=(n,3)); d/=np.maximum(np.linalg.norm(d,axis=1)[:,None],1e-8); r=np.cbrt(self.rng.random(n))*.5; q=(d*r[:,None]*dims).astype(np.float32)
        elif shape=='CYLINDER':
            a=self.rng.random(n)*2*math.pi; r=np.sqrt(self.rng.random(n))*.5; q[:,0]=np.cos(a)*r*dims[0]; q[:,1]=np.sin(a)*r*dims[1]; q[:,2]=(self.rng.random(n)-.5)*dims[2]
        elif shape=='CONE':
            # Unit cone: apex +Z, base -Z; uniform by z-slice volume.
            u=self.rng.random(n); h=np.cbrt(u); z=.5-h; rr=.5*h*np.sqrt(self.rng.random(n)); a=self.rng.random(n)*2*math.pi
            q[:,0]=np.cos(a)*rr*dims[0]; q[:,1]=np.sin(a)*rr*dims[1]; q[:,2]=z*dims[2]
        elif shape=='DISC':
            a=self.rng.random(n)*2*math.pi; r=np.sqrt(self.rng.random(n))*.5; q[:,0]=np.cos(a)*r*dims[0]; q[:,1]=np.sin(a)*r*dims[1]
        elif shape=='LINE': q[:,2]=(self.rng.random(n)-.5)*dims[2]
        else: q=(self.rng.random((n,3),dtype=np.float32)-.5)*dims
        return q+base

    def _base_axes(self,spawn_local):
        s=self.spec; n=len(spawn_local); axes=np.zeros((n,3),np.float32)
        if s.emit_from_epicenter:
            epic=np.asarray(s.epicenter_pos,np.float32)[None,:]
            axes=spawn_local-epic; l=np.linalg.norm(axes,axis=1); bad=l<1e-7
            axes[~bad]/=l[~bad,None]; axes[bad]=np.array([0,0,1],np.float32)
            return axes
        # WoT Y-up maps to Blender Z-up. X remains X. No explicit flag -> local +Z.
        if s.emit_x and not s.emit_y: axes[:]=np.array([1,0,0],np.float32)
        elif s.emit_x and s.emit_y:
            a=self.rng.random(n)*2*math.pi; axes[:,0]=np.cos(a); axes[:,2]=np.sin(a)
        else: axes[:]=np.array([0,0,1],np.float32)
        return axes

    def _cone_dirs(self,axes,n):
        s=self.spec
        spread=float(self.settings_obj.get('wot_preview_dispersion_scale',1.0)) if self.settings_obj else 1.0
        amin,amax=sorted((math.radians(s.start_angle_min*spread),math.radians(s.start_angle_max*spread)))
        amin=max(0.,min(math.pi,amin)); amax=max(amin,min(math.pi,amax))
        # Uniform solid-angle cone. This avoids the P2 visual bias toward the axis.
        c0,c1=math.cos(amin),math.cos(amax); cos_t=self.rng.uniform(c1,c0,n); sin_t=np.sqrt(np.maximum(0.,1.-cos_t*cos_t)); phi=self.rng.random(n)*2*math.pi
        a,u,v=_orthonormal_bases(axes)
        out=(a*cos_t[:,None]
             +u*(sin_t*np.cos(phi))[:,None]
             +v*(sin_t*np.sin(phi))[:,None])
        return out.astype(np.float32,copy=False)

    def _spawn(self,n):
        idx=self._free_indices(n); n=len(idx)
        if not n:return
        s=self.spec; self._serial+=n; self.birth_serial[idx]=np.arange(self._serial-n+1,self._serial+1,dtype=np.uint32); self.alive[idx]=True; self.collided[idx]=False; self.age[idx]=0.
        self.life[idx]=self._uniform(max(.001,s.particle_life_min),max(.001,s.particle_life_max),n); self.delay[idx]=self._uniform(s.particle_delay_min,s.particle_delay_max,n)
        self.base_size[idx]=self._uniform(s.particle_size_min,s.particle_size_max,n); self.render_size[idx]=self.base_size[idx]; self.gravity[idx]=self._uniform(s.gravity_min,s.gravity_max,n); self.wind_weight[idx]=self._uniform(s.wind_weight_min,s.wind_weight_max,n)
        self.angle_speed[idx]=self._uniform(s.angle_speed_min,s.angle_speed_max,n); self.angle[idx]=self._uniform(s.start_angle_min,s.start_angle_max,n); self.gravity_vel[idx]=0.; self.wind_vel[idx]=0.

        dims=np.asarray(s.volume_dims,np.float32); base=np.asarray(s.particle_start,np.float32)+np.asarray(s.epicenter_pos,np.float32); box_extra=2.*np.abs(np.asarray(s.epicenter_box,np.float32)); dims=dims+box_extra
        shape=resolved_shape(self.emitter_obj) if self.emitter_obj is not None else resolved_shape(self.settings_obj)
        local_pos=self._sample_volume(n,shape,dims,base)
        axes=self._base_axes(local_pos); dirs=self._cone_dirs(axes,n); speed=self._uniform(s.speed_min,s.speed_max,n); rv=dirs*speed[:,None]
        ts=self._uniform(s.tangent_speed_min,s.tangent_speed_max,n)
        _a,tangent_axis,_v=_orthonormal_bases(axes)
        tangent=tangent_axis*ts[:,None]

        m=self.emitter_matrix()
        if s.local_particles:
            self.pos[idx]=local_pos; self.radial_vel[idx]=rv; self.tangent_vel[idx]=tangent
        else:
            self.pos[idx]=_transform_points(local_pos,m); self.radial_vel[idx]=_transform_vectors(rv,m); self.tangent_vel[idx]=_transform_vectors(tangent,m)
            inherit=float(self.settings_obj.get('wot_preview_inherit_emitter_velocity',0.0)) if self.settings_obj else 0.0
            if inherit!=0.: self.radial_vel[idx]+=self.emitter_velocity_world[None,:]*inherit
        self.prev_pos[idx]=self.pos[idx]
        self.rot_xyz[idx,0]=self._uniform(s.pitch_min,s.pitch_max,n); self.rot_xyz[idx,1]=self._uniform(s.yaw_min,s.yaw_max,n); self.rot_xyz[idx,2]=self._uniform(s.roll_min,s.roll_max,n)
        # Reused particle slots must not inherit a dead particle's retained path.
        if self.trail_history is not None:
            self.trail_head[idx]=-1; self.trail_count[idx]=0
        self._record_trail(idx)

    def total_velocity(self,idx,norm_age=None):
        if len(idx)==0:return np.empty((0,3),np.float32)
        if norm_age is None:norm_age=np.clip((self.age[idx]-self.delay[idx])/np.maximum(self.life[idx],1e-6),0.,1.)
        sm=curve_array(self.spec.speed_curve,norm_age,1.); tm=curve_array(self.spec.tangent_curve,norm_age,1.)
        return self.radial_vel[idx]*sm[:,None]+self.tangent_vel[idx]*tm[:,None]+self.gravity_vel[idx]+self.wind_vel[idx]

    def set_bounced_velocity(self,idx,v):
        if len(idx)==0:return
        self.radial_vel[idx]=v; self.tangent_vel[idx]=0.; self.gravity_vel[idx]=0.; self.wind_vel[idx]=0.; self.collided[idx]=True

    def step(self,dt,collision_resolver=None):
        t0=time.perf_counter(); s=self.spec; t=self._time
        if self._emitter_active(t):
            rate=max(0.,s.rate*(curve_value(s.rate_curve,t,1.) if s.rate_curve else 1.))
            if s.one_time:
                if not self._one_time_done:self._spawn(max(1,int(round(rate)))); self._one_time_done=True
            else:
                self._spawn_accum+=rate*dt; n=int(self._spawn_accum)
                if n:self._spawn_accum-=n; self._spawn(n)
        idx=np.flatnonzero(self.alive)
        if len(idx):
            self.age[idx]+=dt; dead=self.age[idx]>=(self.life[idx]+self.delay[idx])
            if np.any(dead):self.alive[idx[dead]]=False; idx=idx[~dead]
            if len(idx):
                moving=self.age[idx]>=self.delay[idx]; idxm=idx[moving]
                if len(idxm):
                    norm=np.clip((self.age[idxm]-self.delay[idxm])/np.maximum(self.life[idxm],1e-6),0.,1.); self.prev_pos[idxm]=self.pos[idxm]
                    if not s.no_gravity:
                        gm=curve_array(s.gravity_curve,norm,1.); gvec=np.array([0,0,-1],np.float32)
                        self.gravity_vel[idxm]+=gvec[None,:]*(self.gravity[idxm]*gm*dt)[:,None]
                    if np.any(self.wind_accel): self.wind_vel[idxm]+=self.wind_accel[None,:]*self.wind_weight[idxm,None]*dt
                    vel=self.total_velocity(idxm,norm); self.pos[idxm]+=vel*dt; am=curve_array(s.angle_speed_curve,norm,1.); self.angle[idxm]+=self.angle_speed[idxm]*am*dt
                    self.render_size[idxm]=self.base_size[idxm]*(curve_array(s.size_curve,norm,1.) if s.size_curve else 1.)
                    if collision_resolver is not None: collision_resolver(self,idxm,self.prev_pos[idxm].copy(),self.pos[idxm].copy(),vel.copy())
                    self._record_trail(idxm)
        self._time+=dt; self._maybe_cache(); self.last_step_ms=(time.perf_counter()-t0)*1000.

    def seek(self,target_time,collision_resolver=None):
        target=max(0.,float(target_time)); self.refresh_spec(); dt=self.cfg.fixed_timestep
        # At exact preview time 0 a one-shot emitter must already fire.  The
        # old seek loop executed no step when target == 0, so impact VFX opened
        # on frame_start with every one-time emitter empty until the user moved
        # the timeline. step(0) is safe: it performs the one-time spawn but does
        # not advance particle age, continuous-rate accumulation or physics.
        if target <= 1e-9 and self._time <= 1e-9:
            self.step(0.0, collision_resolver)
            return
        if target+1e-7<self._time:
            candidates=[s for s in self._cache if s['time']<=target+1e-7]
            if candidates:self._restore(max(candidates,key=lambda s:s['time']))
            else:self.reset(clear_cache=False)
        # Large forward scrub: restore the closest cached checkpoint if it is ahead of current state.
        if target-self._time>1.0:
            candidates=[s for s in self._cache if self._time+1e-7<s['time']<=target+1e-7]
            if candidates:self._restore(max(candidates,key=lambda s:s['time']))
        steps=0; max_steps=20000
        while self._time+dt<=target+1e-9 and steps<max_steps:self.step(dt,collision_resolver); steps+=1
        rem=target-self._time
        if rem>1e-7 and steps<max_steps:self.step(rem,collision_resolver)

    def visible_indices(self): return np.flatnonzero(self.alive&(self.age>=self.delay))

    def world_positions(self):
        idx=self.visible_indices(); p=self.pos[idx]
        if not len(p): return np.empty((0,3),np.float32)
        return _transform_points(p,self.emitter_matrix()) if self.spec.local_particles else p

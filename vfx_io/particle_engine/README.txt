WoT External Particle Engine P3
================================

P3 changes:
- Dynamic emitter transforms are state-space correct:
  * ps_particle_local = true: old particles follow emitter transform.
  * non-local: particles are born in world space and do not get dragged when emitter moves.
- Preview-only emitter velocity inheritance factor (default 0.0). Legacy BigWorld had explicit inheritVelocity; current Influx mapping is not yet proven, so this is not exported.
- Timeline backward scrubbing uses deterministic 0.5 s checkpoints including RNG state instead of resetting from time zero every time.
- Emitter guides are edge-only meshes, hidden by default with the Outliner eye.
- Guide/sampling shapes supported: point, box, sphere/ellipsoid, cylinder, cone, disc, line. Raw vt.ui_volume_type is preserved; preview shape can be overridden without changing export data.
- Emission now consumes X/Y/epicenter flags. Epicenter emission gives radial spread; cone directions use uniform solid-angle sampling.
- Tangent, gravity, wind, speed and timeline terms remain separate (no multiplicative runaway).
- Collision preview remains BVH/segment based.

Rendering (billboards, texture, shader, lighting, glow, distortion) remains the next phase.

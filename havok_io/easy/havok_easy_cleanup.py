# -*- coding: utf-8 -*-
"""Optional WoT Python 2.7 runtime helper. Copy into the existing mod's script folder.
Call after a successful spawnDebris() on a component owned by your mod.
No automatic game hooks and no effect on unowned spawners. Native Havok does
not contain a verified lifetime field. A spawner cleans its whole instance.
"""
import math


def schedule_cleanup(component, policy, callback=None):
    """Schedule only one owner-wide lifetime. Pass BigWorld.callback or let us import it.
    Returns callback id (or None for manual cleanup). Different per-bone times
    are deliberately rejected because removeDebris is not a per-bone API.
    The caller must keep the component valid until cleanup or cancel the timer.
    """
    seconds=set(float(x['seconds']) for x in policy['lifetimes'])
    if not seconds or any(math.isnan(t) or math.isinf(t) or t<0 for t in seconds):
        raise ValueError('Invalid Easy lifetime')
    if len(seconds)!=1:
        raise ValueError('One spawner cannot remove individual bone boxes on different timers')
    delay=next(iter(seconds))
    if not delay:return None
    if callback is None:
        import BigWorld
        callback=BigWorld.callback
    done=[False]
    def cleanup():
        if done[0]:return
        done[0]=True
        component.removeDebris()
    return callback(delay,cleanup)

"""Recover native per-section key stride from declared key space. No filename heuristics."""
def section_stride(counts,max_key):
    counts=list(counts)
    if not counts or min(counts)<=0 or max_key<0:raise ValueError('Invalid mesh key space')
    minimum=1<<max(1,(2*max(counts)-1).bit_length())
    if len(counts)==1:return minimum
    # Last section occupies the final key interval; local low bits include triangle side.
    possible=[1<<b for b in range(minimum.bit_length()-1,32) if 0<=max_key-(len(counts)-1)*(1<<b)<2*counts[-1]]
    if len(possible)!=1:raise ValueError('Ambiguous native section key stride')
    return possible[0]

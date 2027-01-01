"""Fail closed on a broken linear algebra backend before interpreting DSR."""
import math
import numpy as np
from tanvil.stats import expected_max

if not __debug__:
    raise SystemExit("Assertions must be enabled")
for order in (32,64):
    k=np.arange(1.,order)
    off=k/np.sqrt(4*k*k-1)
    matrix=np.diag(off[::2])+np.diag(off[1::2],-1)
    u,s,v=np.linalg.svd(matrix)
    reconstruction=float(np.max(np.abs((u*s)@v-matrix)))
    orthogonality=float(np.max(np.abs(u.T @ u - np.eye(len(u)))))
    assert reconstruction<1e-12 and orthogonality<1e-12, (order,reconstruction,orthogonality)
    result=expected_max(1.359512638012236,order)
    assert math.isclose(result,0.2644727774412828,rel_tol=1e-12,abs_tol=0)
    print("SVD",np.__version__,order,reconstruction,orthogonality,flush=True)

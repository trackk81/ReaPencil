"""Exercise retained map programs on actual OpenGL in a private Qt context.

Run with mayapy -s -B tests/maya_direct_brush_gl.py (without standalone).
"""
import ctypes as c
from pathlib import Path
import sys

import numpy as np
from PySide6.QtGui import QGuiApplication, QOpenGLContext, QSurfaceFormat, QOffscreenSurface
from PySide6.QtOpenGL import (QOpenGLFramebufferObject, QOpenGLShader, QOpenGLShaderProgram,
                              QOpenGLVertexArrayObject)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from reatoon import brush_program, uv_graph


def fixtures():
    for kind in range(9):
        yield dict(op='ramp', placement=None, attrs=dict(type=kind, interpolation=1), inputs={},
                   entries=[(0.,(1.,0.,0.)),(.33,(0.,1.,0.)),(.66,(0.,0.,1.)),(1.,(.5,.5,.5))])
    placement = dict(repeatUV=(2.,3.), coverage=(1.,1.), offset=(.07,.13), rotateUV=18.,
                     translateFrame=(.1,.05), mirrorU=True, mirrorV=False, wrapU=True, wrapV=True,
                     rotateFrame=7., stagger=True)
    for p in (None,placement):
        yield dict(op='checker',placement=p,attrs=dict(contrast=.8,uvFilter=bool(p)),
                   inputs=dict(color1=(.9,.1,.2),color2=(0.,.2,1.)))
        yield dict(op='grid',placement=p,attrs=dict(contrast=1.,uWidth=.15,vWidth=.25,uvFilter=bool(p)),
                   inputs=dict(lineColor=(1.,.9,.5),fillerColor=(0.,.3,.4)))
        yield dict(op='bulge',placement=p,attrs=dict(uWidth=.15,vWidth=.25),inputs={})
        pixels = np.random.default_rng(6).random((16,29,4)).astype(np.float32)
        yield dict(op='file',placement=p,attrs={},inputs={},pixels=pixels)


def run():
    app = QGuiApplication.instance() or QGuiApplication([])
    fmt = QSurfaceFormat()
    fmt.setVersion(4,5)
    fmt.setProfile(QSurfaceFormat.CoreProfile)
    ctx = QOpenGLContext()
    ctx.setFormat(fmt)
    assert ctx.create()
    surface = QOffscreenSurface()
    surface.setFormat(ctx.format())
    surface.create()
    assert surface.isValid() and ctx.makeCurrent(surface)
    w, h = 128, 96
    target = QOpenGLFramebufferObject(w,h)
    assert target.isValid() and target.bind()
    vao = QOpenGLVertexArrayObject()
    assert vao.create()
    vao.bind()
    code = (ROOT/'scripts/reatoon/shaders/brush_direct.ogsfh').read_text(encoding='utf8')
    program = QOpenGLShaderProgram()
    assert program.addShaderFromSourceCode(QOpenGLShader.Vertex, """#version 450 core
        void main(){vec2 xy=vec2((gl_VertexID<<1)&2,gl_VertexID&2);
        gl_Position=vec4(xy*2.-1.,0.,1.);}"""),program.log()
    frag = '#version 450 core\nuniform sampler2D brush;\nout vec4 frag;\n'+code+"""
        void main(){frag=vec4(rpEvaluateBrush(brush,gl_FragCoord.xy/vec2(128.,96.)),1.);}"""
    assert program.addShaderFromSourceCode(QOpenGLShader.Fragment, frag),program.log()
    assert program.link() and program.bind(),program.log()
    gl = c.windll.opengl32
    tex = c.c_uint()
    gl.glGenTextures(1,c.byref(tex))
    gl.glBindTexture(0x0DE1,tex)
    gl.glTexParameteri(0x0DE1,0x2801,0x2600)
    gl.glTexParameteri(0x0DE1,0x2800,0x2600)
    gl.glViewport(0,0,w,h)
    y,x = np.indices((h,w))
    uv = np.column_stack(((x.ravel()+.5)/w,(y.ravel()+.5)/h))
    pixels = np.empty((h*w,4),np.uint8)
    stats=[]
    try:
        for i,node in enumerate(fixtures()):
            graph = dict(root=0,nodes=[node])
            values = brush_program.encode(graph)
            height,width = values.shape[:2]
            rgba = np.ones((height,width,4),np.float32)
            rgba[:,:,:3] = values
            gl.glTexImage2D(0x0DE1,0,0x8814,width,height,0,0x1908,0x1406,c.c_void_p(rgba.ctypes.data))
            gl.glDrawArrays(4,0,3)
            gl.glReadPixels(0,0,w,h,0x1908,0x1401,c.c_void_p(pixels.ctypes.data))
            assert gl.glGetError()==0
            expected = np.rint(uv_graph.evaluate(graph,uv).clip(0,1)*255).astype(np.int16)
            delta = np.abs(expected-pixels[:,:3]).max(axis=1)
            score = float(np.mean(delta<=1)*100)
            stats.append(score)
            print(i,node['op'],round(score,4),'max',int(delta.max()),'records',height*width)
    finally:
        gl.glDeleteTextures(1,c.byref(tex))
        vao.release()
        vao.destroy()
        program.release()
        target.release()
        del program, target
        ctx.doneCurrent()
        surface.destroy()
    assert len(stats)==17 and min(stats)>=99
    print('PASS',len(stats),'GL brush probes',w*h,'per case')


if __name__=='__main__':
    run()

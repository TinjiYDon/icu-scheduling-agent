"""Plot per-scene timing ratios and prespecified aggregate versus original or previous."""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from paper_data import OUT, read
def render():
    d=read(OUT/'speed_summary.json');assert d['match'] and len(d['pairs'])==48
    plt.rcParams.update({'font.sans-serif':['Microsoft YaHei','DejaVu Sans'],'axes.unicode_minus':False})
    fig=plt.figure(figsize=(11.9,5.4),dpi=150)
    ax=fig.add_axes([.20,.205,.625,.54])
    fig.text(.042,.886,'相同分床结果下，求解速度提高了多少？',color='#142f41',weight='bold',fontsize=19)
    fig.text(.042,.803,'160 / 320 床   ·   48 个场景   ·   每场 60 期、重复 3 次   ·   加速倍数越大越快',color='#486374',fontsize=11)
    ax.set_xlim(.85,4.2);ax.set_ylim(-.53,2.58)
    ax.set_xticks([1,1.5,2,2.5,3,3.5,4]);ax.set_xticklabels(['1×','1.5×','2×','2.5×','3×','3.5×','4×'])
    ax.tick_params(length=0,pad=8,labelcolor='#324d5b')
    ax.spines[:].set_visible(False);ax.grid(axis='x',color='#ecf0f4',zorder=0)
    ax.axvline(1,color='#8799a3',lw=1);ax.axvline(1.5,color='#b87535',lw=1.15,ls='--')
    axis=[('original','single',d['speed']['single'],'单进程相对原版','#057971'),('previous','single',d['versus_previous'],'单进程相对上一版','#3e5aa3'),('original','parallel',d['speed']['parallel'],'四进程相对原版','#75529a')]
    ax.set_yticks([2,1,0],[x[3] for x in axis])
    for n,(u,v,t,label,col) in enumerate(axis):
        y=2-n
        vals=sorted(x[u]/x[v] for x in d['pairs'])
        assert len(vals)==48
        offset=[((11*j)%17-8)*.025 for j in range(len(vals))]
        ax.scatter(vals,y+np.array(offset),s=22,alpha=.43,color=col,edgecolors='none',zorder=2)
        l,h=t['ci'];m=t['ratio']
        ax.plot([l,h],[y,y],color=col,lw=3.4,solid_capstyle='round',zorder=3)
        ax.scatter(m,y,marker='D',s=78,color=col,edgecolors='white',linewidth=1,zorder=4)
        ax.text(4.28,y+.08,f'{m:.2f}×',va='center',color=col,weight='bold',fontsize=14)
        ax.text(4.28,y-.15,f'[{l:.2f}, {h:.2f}]',va='center',fontsize=9.5,color='#445c6c')
    fig.text(.042,.085,'浅色点为各场景的加速倍数。菱形为整场耗时中位数之和的比值，横线为按 12 个事件种子整簇重采的 95% 区间。',fontsize=9.5,color='#3d5564')
    fig.text(.042,.033,'虚线为 1.5 倍目标。四进程含并行收益，单进程只比较算法。运行时间受硬件和同机负载影响。',fontsize=9.5,color='#536c7b')
    fig.savefig(OUT/'speed.png',facecolor='white')
    plt.close(fig)
if __name__=='__main__':render()

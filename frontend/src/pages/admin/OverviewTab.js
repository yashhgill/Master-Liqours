import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { FaArrowUp, FaArrowDown } from 'react-icons/fa';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

const Stat = ({ label, value, accent, sub, trend }) => (
  <div style={{ padding: 20, border: '1px solid rgba(255,255,255,0.08)', borderRadius: 16, background: 'rgba(255,255,255,0.03)' }}>
    <div style={{ fontSize: 12, fontWeight: 500, color: 'rgba(255,255,255,0.55)', marginBottom: 8 }}>{label}</div>
    <div className="tabular-nums" style={{ fontFamily: "'Bebas Neue',sans-serif", fontSize: 36, color: accent ? '#ff007f' : '#fff', lineHeight: 1 }}>{value}</div>
    {sub && (
      <div style={{ display: 'flex', alignItems: 'center', gap: 4, marginTop: 8, fontSize: 12, color: 'rgba(255,255,255,0.5)' }}>
        {trend === 'up' && <FaArrowUp size={9} style={{ color: '#39ff14' }} />}
        {trend === 'down' && <FaArrowDown size={9} style={{ color: '#ff5c8a' }} />}
        {sub}
      </div>
    )}
  </div>
);

// Simple bar chart — no external lib needed
const BarChart = ({ data }) => {
  if (!data || data.length === 0) return <div style={{ color: 'rgba(255,255,255,0.45)', fontSize: 13 }}>No sales in the last 7 days</div>;
  const max = Math.max(...data.map(d => d.revenue), 1);
  return (
    <div style={{ display: 'flex', alignItems: 'flex-end', gap: 6, height: 120, padding: '0 4px' }}>
      {data.map((d, i) => (
        <div key={i} style={{ flex: 1, display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 4 }}>
          <div className="tabular-nums" style={{ fontSize: 11, color: 'rgba(255,255,255,0.5)', whiteSpace: 'nowrap' }}>
            {d.revenue > 0 ? `RM${d.revenue >= 1000 ? (d.revenue/1000).toFixed(1)+'k' : d.revenue}` : '—'}
          </div>
          <div style={{ width: '100%', borderRadius: '4px 4px 0 0', minHeight: 2,
            height: `${Math.max(2, (d.revenue / max) * 88)}px`,
            background: i === data.length - 1 ? '#ff007f' : 'rgba(255,255,255,0.14)'
          }} />
          <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.45)', whiteSpace: 'nowrap' }}>{d.date}</div>
        </div>
      ))}
    </div>
  );
};

const OverviewTab = () => {
  const [a, setA] = useState(null);
  const [orders, setOrders] = useState([]);

  useEffect(() => {
    Promise.all([
      axios.get(`${API}/admin/analytics`, { withCredentials: true }),
      axios.get(`${API}/admin/all-orders`, { params: { limit: 10 }, withCredentials: true }),
    ]).then(([an, or]) => {
      setA(an.data);
      setOrders(or.data || []);
    }).catch(() => {});
  }, []);

  if (!a) return (
    <div className="grid grid-cols-2 sm:grid-cols-4" style={{ gap: 12 }}>
      {[1,2,3,4].map(i => <div key={i} style={{ height: 100, borderRadius: 16, background: 'rgba(255,255,255,0.04)' }} />)}
    </div>
  );

  const todayVsYest = a.yesterday_sales > 0
    ? ((a.today_sales - a.yesterday_sales) / a.yesterday_sales * 100).toFixed(1)
    : null;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }} data-testid="admin-overview-panel">

      {/* Stat cards */}
      <div className="grid grid-cols-2 sm:grid-cols-4" style={{ gap: 12 }}>
        <Stat label="Total revenue" accent value={`RM${Math.round(a.total_sales||0).toLocaleString('en-MY')}`}
          sub="All time, excluding cancelled orders" />
        <Stat label="Today's sales" value={`RM${Math.round(a.today_sales||0).toLocaleString('en-MY')}`}
          sub={todayVsYest !== null ? `${todayVsYest > 0 ? '+' : ''}${todayVsYest}% vs yesterday` : `RM${Math.round(a.yesterday_sales||0).toLocaleString('en-MY')} yesterday`}
          trend={todayVsYest > 0 ? 'up' : todayVsYest < 0 ? 'down' : null} />
        <Stat label="Total orders" value={(a.total_orders||0).toLocaleString('en-MY')}
          sub={`${a.today_orders||0} today`} />
        <Stat label="Pending orders" value={a.pending_orders||0}
          sub={a.pending_orders > 0 ? 'Waiting to be confirmed' : 'Nothing waiting'} />
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2" style={{ gap: 16 }}>

        {/* Revenue chart */}
        <div style={{ background: 'rgba(255,255,255,0.02)', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 16, padding: 20 }}>
          <div style={{ fontSize: 14, fontWeight: 600, color: '#fff', marginBottom: 16 }}>Revenue, last 7 days</div>
          <BarChart data={a.daily_revenue || []} />
        </div>

        {/* Top products */}
        <div style={{ background: 'rgba(255,255,255,0.02)', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 16, padding: 20 }}>
          <div style={{ fontSize: 14, fontWeight: 600, color: '#fff', marginBottom: 16 }}>Top bottles, last 30 days</div>
          {(a.top_products || []).length === 0
            ? <div style={{ color: 'rgba(255,255,255,0.25)', fontSize: 13 }}>No sales yet</div>
            : (a.top_products || []).map((p, i) => (
              <div key={i} style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10 }}>
                <div className="tabular-nums" style={{ fontSize: 13, color: 'rgba(255,255,255,0.45)', width: 20 }}>{i+1}</div>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 13, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{p.name}</div>
                  <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.5)' }}>{p.sold} sold</div>
                </div>
                <div className="tabular-nums" style={{ fontSize: 13, fontWeight: 500, color: 'rgba(255,255,255,0.8)', flexShrink: 0 }}>RM{Math.round(p.price)}</div>
              </div>
            ))
          }
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-2" style={{ gap: 16 }}>

        {/* Sales by staff */}
        <div style={{ background: 'rgba(255,255,255,0.02)', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 16, padding: 20 }}>
          <div style={{ fontSize: 14, fontWeight: 600, color: '#fff', marginBottom: 16 }}>Sales by staff</div>
          {(a.staff_sales || []).length === 0
            ? <div style={{ color: 'rgba(255,255,255,0.25)', fontSize: 13 }}>No staff sales yet.</div>
            : (a.staff_sales || []).sort((x,y)=>(y.sales||0)-(x.sales||0)).map((s, i) => (
              <div key={i} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '10px 14px', background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.06)', borderRadius: 14, marginBottom: 8 }} data-testid="overview-staff-row">
                <div>
                  <div style={{ fontWeight: 700, fontSize: 14 }}>{s.name}</div>
                  <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.35)' }}>{s.orders || 0} orders</div>
                </div>
                <div className="tabular-nums" style={{ fontSize: 15, fontWeight: 500, color: '#fff' }}>RM{Math.round(s.sales||0).toLocaleString('en-MY')}</div>
              </div>
            ))
          }
        </div>

        {/* Recent orders */}
        <div style={{ background: 'rgba(255,255,255,0.02)', border: '1px solid rgba(255,255,255,0.07)', borderRadius: 16, padding: 20 }}>
          <div style={{ fontSize: 14, fontWeight: 600, color: '#fff', marginBottom: 16 }}>Recent orders</div>
          {orders.length === 0
            ? <div style={{ color: 'rgba(255,255,255,0.25)', fontSize: 13 }}>No orders yet</div>
            : orders.slice(0, 8).map((o) => (
              <div key={o.order_id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '10px 14px', background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.06)', borderRadius: 14, marginBottom: 8 }} data-testid="overview-order-row">
                <div>
                  <div style={{ fontWeight: 700, fontSize: 13 }}>#{o.order_id.slice(0,8).toUpperCase()}</div>
                  <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.35)' }}>{new Date(o.created_at).toLocaleDateString('en-MY')}</div>
                </div>
                <div style={{ textAlign: 'right' }}>
                  <div className="tabular-nums" style={{ fontSize: 15, fontWeight: 500, color: '#fff' }}>RM{Math.round(o.total).toLocaleString('en-MY')}</div>
                  <span style={{ fontSize: 12, fontWeight: 500, color: o.status==='delivered'?'#39ff14':o.status==='cancelled'?'#ff5c8a':'#ffd27a' }}>{o.status.charAt(0).toUpperCase() + o.status.slice(1)}</span>
                </div>
              </div>
            ))
          }
        </div>
      </div>
    </div>
  );
};

export default OverviewTab;

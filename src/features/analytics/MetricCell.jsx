import styles from './DeliveryMetrics.module.css'

export default function MetricCell({ label, value, hint }) {
  return (
    <div className={styles['metric-cell']}>
      <div className={styles['metric-label']}>{label}</div>
      <div className={styles['metric-value']}>{value}</div>
      {hint ? <div className={styles['metric-hint']}>{hint}</div> : null}
    </div>
  )
}

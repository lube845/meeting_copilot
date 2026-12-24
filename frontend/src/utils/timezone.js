/**
 * Dayjs timezone utility
 */
import dayjs from 'dayjs'
import utc from 'dayjs/plugin/utc'
import timezone from 'dayjs/plugin/timezone'

dayjs.extend(utc)
dayjs.extend(timezone)

// 默认时区
export const getTimezone = () => {
  if (typeof window !== 'undefined' && window.__TZ__) {
    return window.__TZ__
  }
  return 'Asia/Shanghai'
}

function toZoned(date) {
  if (!date) return null
  const parsed = dayjs(date)
  if (!parsed.isValid()) return null
  const zoned = dayjs.tz(date, getTimezone())
  return zoned.isValid() ? zoned : null
}

export function formatDate(date, formatStr = 'YYYY-MM-DD HH:mm:ss') {
  const zoned = toZoned(date)
  return zoned ? zoned.format(formatStr) : '-'
}

export function formatDateOnly(date) {
  const zoned = toZoned(date)
  return zoned ? zoned.format('YYYY-MM-DD') : '-'
}

export function now() {
  return dayjs().tz(getTimezone())
}

export function startOfDay(date) {
  const zoned = toZoned(date)
  return zoned ? zoned.startOf('day') : null
}

export function endOfDay(date) {
  const zoned = toZoned(date)
  return zoned ? zoned.endOf('day') : null
}

export default {
  formatDate,
  formatDateOnly,
  now,
  startOfDay,
  endOfDay,
  dayjs,
  getTimezone
}
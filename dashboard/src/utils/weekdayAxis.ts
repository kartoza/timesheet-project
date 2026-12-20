import moment from "moment";

/**
 * The planner hides Saturday and Sunday by drawing the timeline on a compressed
 * "weekday axis": every Monday-Friday is one 24h day and the weekends do not exist.
 * Everything outside the timeline keeps using real timestamps; only the values handed
 * to / received from the timeline go through these helpers.
 */
export const DAY = 24 * 60 * 60 * 1000
export const AXIS_WEEK_DAYS = 5

// A Monday, local midnight
const ORIGIN = moment('2000-01-03').valueOf()

const dayIndex = (dayStart: moment.Moment) => Math.round(dayStart.diff(ORIGIN, 'days', true))

const realDayStart = (index: number) => {
  const week = Math.floor(index / AXIS_WEEK_DAYS)
  return moment(ORIGIN).add(week, 'weeks').add(index - week * AXIS_WEEK_DAYS, 'days')
}

/** Real timestamp -> axis timestamp. Weekend moments land on the following Monday 00:00. */
export const toAxis = (time: number) => {
  const dayStart = moment(time).startOf('day')
  const weekday = dayStart.isoWeekday() - 1
  const week = Math.round(dayStart.clone().startOf('isoWeek').diff(ORIGIN, 'weeks', true))
  if (weekday >= AXIS_WEEK_DAYS) {
    return moment(ORIGIN).add(week * AXIS_WEEK_DAYS + AXIS_WEEK_DAYS, 'days').valueOf()
  }
  return moment(ORIGIN).add(week * AXIS_WEEK_DAYS + weekday, 'days').valueOf() + (time - dayStart.valueOf())
}

/** Axis timestamp -> real timestamp. */
export const fromAxis = (axisTime: number) => {
  const dayStart = moment(axisTime).startOf('day')
  return realDayStart(dayIndex(dayStart)).valueOf() + (axisTime - dayStart.valueOf())
}

/**
 * Like fromAxis, for the exclusive end of an item: Monday 00:00 means "end of Friday",
 * which is stored as Saturday 00:00 (the end of the last visible day).
 */
export const fromAxisEnd = (axisTime: number) => {
  const dayStart = moment(axisTime).startOf('day')
  const index = dayIndex(dayStart)
  if (axisTime === dayStart.valueOf() && index % AXIS_WEEK_DAYS === 0) {
    return realDayStart(index - 1).add(1, 'day').valueOf()
  }
  return fromAxis(axisTime)
}

export const isWeekend = (time: number) => moment(time).isoWeekday() > AXIS_WEEK_DAYS

/** Exclusive end of a schedule that covers `workingDays` weekdays starting at `start`. */
export const addWorkingDays = (start: number, workingDays: number) =>
  fromAxisEnd(toAxis(start) + workingDays * DAY)

/** Weekdays covered by a schedule from `start` up to the exclusive `end`. */
export const countWorkingDays = (start: number, end: number) =>
  Math.round((toAxis(end) - toAxis(start)) / DAY)

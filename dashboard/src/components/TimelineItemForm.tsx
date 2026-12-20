import React, {useEffect, useState} from "react";
import moment from "moment";
import {
  Box, Checkbox, CircularProgress, FormControlLabel, Grid, Modal, TextField, Typography
} from "@mui/material";
import {DatePicker, LocalizationProvider} from "@mui/x-date-pickers";
import {AdapterDateFns} from "@mui/x-date-pickers/AdapterDateFns";
import TButton from "../loadable/Button";
import {GroupInterface} from "./TimelinePlanner";
import TaskAutocomplete from "./TaskAutocomplete";
import {mapScheduleToItem} from "../utils/schedule_data";
import {addWorkingDays, countWorkingDays, isWeekend} from "../utils/weekdayAxis";


const style = {
  position: 'absolute' as 'absolute',
  top: '50%',
  left: '50%',
  transform: 'translate(-50%, -50%)',
  width: 400,
  bgcolor: 'background.paper',
  border: '2px solid #000',
  boxShadow: 24,
  p: 4,
};

export interface ItemTaskInterface {
  id: string,
  label: string
}

export interface ItemFormInterface {
  open: boolean,
  onClose: Function,
  onUpdate?: Function,
  onAdd: Function,
  selectedGroup: GroupInterface | null,
  startTime?: Date | null,
  endTime?: Date | null,
  selectedTask?: ItemTaskInterface | null,
  notes?: string,
  hoursPerDay?: number,
  isEditMode?: boolean,
  isUserRowNote?: boolean
}

export default function ItemForm(props: ItemFormInterface) {
  const [open, setOpen] = useState<boolean>(false)
  const [startTime, setStartTime] = useState<any | null>(new Date());
  const [isLoading, setIsLoading] = useState<boolean>(false)
  const [duration, setDuration] = useState<number>(1)
  const [selectedTask, setSelectedTask] = useState<ItemTaskInterface | null>(null)
  const [notes, setNotes] = useState<string>('');
  const [halfDay, setHalfDay] = useState<boolean>(false);

  useEffect(() => {
    if (props.hoursPerDay && props.hoursPerDay < 7) {
      setHalfDay(true)
    } else {
      setHalfDay(false)
    }
    if (props.open) {
      setOpen(true)
      setDuration(1)
      setIsLoading(false)
    }
    if (props.startTime) {
      setStartTime(props.startTime)
    }
    if (props.selectedGroup) {
    }
    if (props.isUserRowNote) {
      setSelectedTask(null)
    } else if (props.selectedTask) {
      setSelectedTask(props.selectedTask)
    } else {
      setSelectedTask(null)
    }
    if (props.endTime && props.startTime) {
      let _startTime = props.startTime
      let _endTime = props.endTime
      if (props.startTime.constructor === Number) {
        _startTime = new Date(props.startTime)
        setStartTime(_startTime)
      }
      if (props.endTime.constructor === Number) {
        _endTime = new Date(props.endTime)
      }
      setDuration(countWorkingDays(_startTime.valueOf(), _endTime.valueOf()));
    }
    if (props.notes) {
      setNotes(props.notes)
    }
  }, [props])

  const handleClose = () => {
    setNotes('')
    if (isLoading) return
    setOpen(false)
    props.onClose()
  }

  const submitAdd = async () => {
    setIsLoading(true)
    const start = new Date(startTime.toISOString())
    // Duration counts weekdays only; the API takes the last day inclusive
    const end = moment(addWorkingDays(startTime.getTime(), duration)).subtract(1, 'day').toDate()
    const url = '/api/add-schedule/'
    const formData = new FormData();
    formData.append('start_time', '' + start.getTime())
    formData.append('end_time', '' + end.getTime())
    formData.append('notes', notes)
    // @ts-ignore
    formData.append('hours_per_day', halfDay ? 3.5 : 7)
    if (selectedTask) {
      formData.append('task_id', selectedTask.id)
    }
    if (props.selectedGroup) {
      if (props.selectedGroup.userId) {
        formData.append('user_id', props.selectedGroup.userId)
      }
      if (props.selectedGroup.projectId) {
        formData.append('project_id', props.selectedGroup.projectId)
      }
    }
    await fetch(url, {
      credentials: 'include',
      method: 'POST',
      body: formData,
      headers: {
        'Accept': 'application/json',
        'X-CSRFToken': (window as any).csrftoken
      },
    })
      .then(response => response.json())
      .then((result: any) => {
        setIsLoading(false)
        if (result['new']) {
          let item = result['new'];
          const newSchedule = Object.assign(mapScheduleToItem(item), {
            group: item.group ? item.group : (props.selectedGroup ? props.selectedGroup.id : null)
          })
          const updated: any = {}
          if (result['updated']) {
            for (const updatedItem of result['updated']) {
              updated[updatedItem.id] = mapScheduleToItem(updatedItem)
            }
          }
          props.onAdd(newSchedule, updated)
        }
      })
      .catch(error => {
        console.log('Error :', error)
        setIsLoading(false)
      })
      handleClose()
  }

  return (<Modal
      open={open}
      onClose={handleClose}
      aria-labelledby="modal-modal-title"
      aria-describedby="modal-modal-description"
    >
      <Box sx={style}>
        <Typography id="modal-modal-title" variant="h6" component="h2">
          { props.isEditMode ? 'Update data' : 'Add new data' }
        </Typography>
        <div>
           <LocalizationProvider dateAdapter={AdapterDateFns}>
             <Grid container spacing={2} style={{ marginTop: 10 }}>
               { !props.isUserRowNote ? <>
                 <Grid item xs={12} className="time-picker">
                   <TextField
                     id="project-text-input"
                     label="Project"
                     disabled={isLoading}
                     style={{ width: '100%' }}
                     value={props.selectedGroup ? props.selectedGroup.rightTitle : ''}
                     InputProps={{
                       readOnly: true,
                     }}
                   />
                 </Grid>
                 <Grid item xs={12}>
                   <TaskAutocomplete selectedProjectId={props.selectedGroup?.projectId}
                                     selectedTask={selectedTask}
                                     onTaskSelected={(task: ItemTaskInterface | null) => {
                                       setSelectedTask(task)
                                     }}/>
                 </Grid>
               </> : null }
               <Grid item xs={12} className="time-picker">
                 <DatePicker
                   value={startTime}
                   disabled={isLoading}
                   onChange={(newValue) => setStartTime(newValue)}
                   shouldDisableDate={(date: Date) => isWeekend(date.getTime())}
                   // renderInput={(params) => <TextField {...params}
                   //                                     label='Start Time'
                   //                                     sx={{width: "100%"}}/>}
                 />
               </Grid>
               <Grid item xs={12}>
                 <TextField
                   id="duration-input"
                   label="Duration (working days)"
                   style={{ width: '100%' }}
                   value={duration}
                   disabled={isLoading}
                   type={'number'}
                   onChange={(event) => {
                     const newDuration = parseInt(event.target.value);
                     setDuration(newDuration)
                   }}
                 />
                 <FormControlLabel
                   control={
                     <Checkbox
                       checked={halfDay}
                       onChange={(event) => setHalfDay(event.target.checked)}
                       name="halfDay"
                     />
                   }
                   label="Half Day"
                 />
               </Grid>
               <Grid item xs={12}>
                 <TextField
                     value={notes}
                     id={'notes'}
                     label="Notes"
                     multiline
                     rows={4}
                     onChange={(event) => {
                       setNotes(event.target.value + '')
                     }}
                     style={{ width: '100%' }}
                 />
               </Grid>
               <Grid item xs={12}>
                 { props.isEditMode ?
                   <TButton color="success" variant="contained" size="large" sx={{width: '100%', marginTop: -1}}
                        onClick={() => {
                          setIsLoading(true)
                          if (props.onUpdate) {
                            props.onUpdate(
                                startTime,
                                notes,
                                selectedTask,
                                duration,
                                halfDay ? 3.5 : 7
                            )
                            handleClose()
                          }
                        }}
                        disabled={isLoading || (!selectedTask && !notes.trim())}
                        disableElevation>{isLoading ?
                        <CircularProgress color="inherit" size={20}/> : "Update"}
                   </TButton> : <TButton color="success" variant="contained" size="large" sx={{width: '100%', marginTop: -1}}
                                         onClick={submitAdd}
                                         disabled={isLoading || (!selectedTask && !notes.trim())}
                                         disableElevation>{isLoading ?
                         <CircularProgress color="inherit" size={20}/> : "Add"}
                     </TButton> }
               </Grid>
             </Grid>
           </LocalizationProvider>
        </div>
      </Box>
    </Modal>
  )
}

# Schedule-Notification System
Schedule Notification. The notification appears once the timer expires. It is made with Python and executed through a shell

## Features:
- Schedule tasks
- Desktop notifications
- Background reminders
  
## Requirements:
Make sure Python and the shell script are located in the appropriate project folder.

## Install required dependencies:
```
sudo apt update
sudo apt install python3 python3-tk libnotify-bin pulseaudio-utils
```
## Verify if the modules are available
```
python3 -c "import tkinter, sqlite3, fcntl; print('All modules available!')"
```
## Give access to execute
```
chmod +x ./install.sh
./install.sh
```
## Format
```
- title
- @ for date and time
- ! priority (high, med, low)
- # Category
- ~ repeation (daily, weekly, monthly, yearly)
- r reminder intervals before due time
```

## GUI
```
python3 remindme.py
```
Click + Detailed to open the task creation form.

Unlike quick-add, the GUI does not require symbols such as @, !, #, or ~. Simply enter the information into the corresponding fields and click Save.

You can also:
- Delete tasks
- Snooze reminders
- Edit existing tasks
- Mark tasks as done

## Example
```
Title @date time !priority #category ~repeat rreminders

Study Mathematics @tomorrow 5pm !high #school ~daily r0,15,1h
```

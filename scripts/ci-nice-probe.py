"""Temporary CI probe: does lowering the priority stick on the runner?"""
import os, platform, subprocess, sys, threading
print("python", sys.version.split()[0], platform.platform(), "uid", os.getuid())
print("parent prio", os.getpriority(os.PRIO_PROCESS, 0))
if len(sys.argv) == 1:
    child = ("import os,threading;"
             "r=os.nice(10);print('child nice() ->',r,'getpriority ->',os.getpriority(os.PRIO_PROCESS,0));"
             "t=threading.Thread(target=lambda:print('child thread getpriority ->',os.getpriority(os.PRIO_PROCESS,0)));t.start();t.join();"
             "os.setpriority(os.PRIO_PROCESS,0,15);print('after setpriority(15) ->',os.getpriority(os.PRIO_PROCESS,0));"
             "import subprocess;print(subprocess.run(['ps','-o','pid,nice,pri,command','-p',str(os.getpid())],capture_output=True,text=True).stdout)")
    subprocess.run([sys.executable, "-c", child])
    print(subprocess.run(["nice", "-n", "10", sys.executable, "-c",
                          "import os;print('under nice(1):',os.getpriority(os.PRIO_PROCESS,0))"],
                         capture_output=True, text=True).stdout)
    print(subprocess.run(["sh", "-c", "renice -n 5 -p $$; ps -o pid,nice -p $$"],
                         capture_output=True, text=True))

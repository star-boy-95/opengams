from openpyxl import load_workbook
import glob,opengams
w=load_workbook(glob.glob('COAL*/output/*.xlsx')[0],read_only=True,data_only=True)
print(opengams.__file__)
for s,col in [('Report',7),('flow',10)]:
 n=0
 for row in w[s].values:
  if isinstance(row[col],(float,int)):
   n+=1
   if n==1:print(row)
 print(s,n)

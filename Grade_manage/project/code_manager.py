"""
功能：管理学生成绩信息

学生成绩信息：
1、学号：no
2、语文成绩：chinese
3、数学成绩：math
4、英语成绩：english

function:
1、find_code(no)
2、add_code(code_info)
3、delete_code(no)
"""

from student_manager import find_student


from static_variable import CODE_INFO


def find_code(no):
    # 判空
    if not CODE_INFO:
        return False
    # 遍历学生成绩信息列表 CODE_INFO
    for i in CODE_INFO:
        if i['no'] == no:
            return i
    # 如果没找到返回False
    return False


def add_code(code_info):
    # 查询是否已添加该学生信息
    stu_i = find_student(code_info['no'])
    if stu_i:
        # 查找学生成绩信息
        code_i = find_code(code_info['no'])
        # 如果找到，return False
        if code_i:
            print('已添加过该学生成绩信息，不需要重复添加！')
            return False
        else:
            # 如果没找到，就添加该学生成绩信息
            CODE_INFO.append(code_info)
    else:
        # 如果找不到学生信息，给出提示，并且 return False
        print('未找到该学生信息！')
        return False


def delete_code(no):
    # 查找学生成绩信息
    code_i = find_code(no)
    if code_i:
        number = CODE_INFO.index(code_i)
        del CODE_INFO[number]
    else:
        print('未找到该学生成绩信息，无法删除！')

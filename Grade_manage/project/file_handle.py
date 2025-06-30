"""
功能：实现文件的读写操作
函数：
    1、read_file：
        :params  file_path 文件路径
        :return  文件内容
    2、write_file：
        :param  file_path 文件路径
        :return  成功返回 True，失败返回 False
    3、handle_file：
        :param  file_path 文件路径
        :return result 处理结果
"""


def read_file(file_path):
    file = open(file_path, encoding='utf-8')
    cont = file.read()
    file.close()
    return cont


def write_file(file_path, content, mode='w'):
    try:
        file = open(file_path, mode, encoding='utf-8')
        file.write(content)
        file.close()
    except Exception:
        return False
    return True


def handle_file(file_path):
    cont = read_file(file_path)
    cont = cont.split('\n')
    list1 = []
    for item in cont:
        item_cont = item.split(' ')
        print(item_cont)
        dict1 = {'no': item_cont[0],
                 'name': item_cont[1],
                 'class': item_cont[2]}
        list1.append(dict1)
    return list1


if __name__ == '__main__':
    # content = read_file('text.txt')
    # print(content)
    # write_file('text.txt', 'Hello World', 'a')
    cont = handle_file('student_info.txt')
    print(cont)

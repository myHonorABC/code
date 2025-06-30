"""
类的私有属性和对象的私有属性都没法继承
被保护属性：_age
"""
class Person:
    def __init__(self, name, age):
        self.name = name
        self.__age = age

    def show(self):
        print(self.name, self.__age)


class Student(Person):
    def __init__(self, name, age, class_n):
        # Person.__init__(self, name, age)
        self.class_n = class_n

    def show(self):
        print(self.name, self.__age, self.class_n)


class You(Student):
    def __init__(self, name, age, class_n, xuehao):
        Person.__init__(self, name, age)
        self.xuehao = xuehao


p = Person('小明', 20)
p.show()
s = Student('小明', 20, '人工智能23301')
s.show()
